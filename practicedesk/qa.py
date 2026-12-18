"""Retrieval + evidence-backed answers + workspace-scoped result reuse."""
import copy
import hashlib
import json
import re
import threading
import time
from collections import OrderedDict

from . import core

PIPELINE_VERSION = "qa-v1"   # part of the cache key: bump when retrieval/answer logic changes
STOP = set("a an the of for to in on at is are was were be been it its this that these those and or but what who whom which when where how does do did "
           "our we us my me you your their his her listed list state states stated please tell show give any there by from with as about into than then "
           "can could should would will shall may might not no yes if so such per".split())
SYN = {"claim": ["remedy", "request", "claims"], "deadline": ["within", "days", "due", "period", "received"],
       "delayed": ["delay", "late"], "supplier": ["vendor", "seller"], "price": ["rate", "amount"], "total": ["amount", "due"]}
ROLE_WORDS = set("supplied supplier suppliers supply vendor seller sold manufactured manufacturer manufacturers manufacturer's supplier's manufacture "
                 "gstin gst number billed bill buyer registration registrant cite separately stock belongs belong listed bill's invoice".split())
ROLE_RE = re.compile(r"\b(suppl\w*|vendor|seller|sold|manufactur\w*|gstin|gst number|bill(?:ed)?[- ]to|buyer|registrant)\b", re.I)


def stem(w):
    w = w.lower()
    for suf in ("ing", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)]
    return w


def toks(s):
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def core_tokens(question):
    out = []
    for t in toks(question):
        if t in STOP or len(t) < 2:
            continue
        if t not in out:
            out.append(t)
    return out


class Cache:
    """In-process LRU+TTL. Key embeds firm, client, scope, normalised query, workspace version, pipeline version."""
    def __init__(self, max_entries=256, ttl=600):
        self.max, self.ttl = max_entries, ttl
        self.d, self.lock = OrderedDict(), threading.Lock()
        self.hits = self.misses = 0

    @staticmethod
    def key(firm_id, client_id, scope, question, version):
        norm = " ".join(toks(question))
        raw = f"{PIPELINE_VERSION}|f{firm_id}|c{client_id}|{scope or 'all'}|v{version}|{norm}"
        return hashlib.sha1(raw.encode()).hexdigest()[:16], raw

    def get(self, k):
        with self.lock:
            e = self.d.get(k)
            if e and time.time() - e[0] < self.ttl:
                self.d.move_to_end(k)
                self.hits += 1
                return copy.deepcopy(e[1])
            if e:
                del self.d[k]
            self.misses += 1
            return None

    def put(self, k, v):
        with self.lock:
            self.d[k] = (time.time(), copy.deepcopy(v))
            self.d.move_to_end(k)
            while len(self.d) > self.max:
                self.d.popitem(last=False)


CACHE = Cache()


def _fts_query(core):
    terms = []
    for t in core:
        terms.append(t)
        terms += SYN.get(t, [])
    return " OR ".join(f'"{t}"' for t in dict.fromkeys(terms))


def _cov(core, text):
    ts = {stem(t) for t in toks(text)}
    hit = 0
    for t in core:
        group = [t] + SYN.get(t, [])
        if any(stem(g) in ts for g in group):
            hit += 1
    return hit / max(1, len(core))


def _cite(d, page, bbox, extra=None):
    c = {"doc_id": d["id"], "filename": d["filename"], "page": page, "bbox": bbox,
         "link": f"/#/c/{d['client_id']}/d/{d['id']}/p/{page}" + (("?bbox=" + ",".join(f"{x:.4f}" for x in bbox)) if bbox else "")}
    if extra:
        c.update(extra)
    return c


def retrieve(firm_id, client_id, question, doc_id=None, k=6):
    """Ranked clause-level evidence from READY docs of this client within this firm only."""
    ct = core_tokens(question)
    if not ct:
        return [], 0.0
    sql = ("select c.*, d.filename, bm25(chunks_fts, 1.0, 0.3) as score from chunks_fts "
           "join chunks c on c.id=chunks_fts.rowid join documents d on d.id=c.doc_id "
           "where chunks_fts match ? and c.client_id=? and c.firm_id=? and d.status='ready'")
    args = [_fts_query(ct), client_id, firm_id]
    if doc_id:
        sql += " and c.doc_id=?"
        args.append(doc_id)
    rows = core.q(sql + " order by score limit 40", args)
    cands = []
    for r in rows:
        cov = _cov(ct, r["text"] + " " + (r["section"] or ""))
        norm = " ".join(toks(r["text"]))
        phrase = sum(1 for a, b in zip(ct, ct[1:]) if (a + " " + b) in norm)
        cands.append({"row": r, "cov": cov, "rank": cov * 3 + (-r["score"]) * 0.15 + phrase * 0.5})
    cands.sort(key=lambda c: -c["rank"])
    best_cov = max((c["cov"] for c in cands), default=0.0)
    return cands[:k], best_cov


def _neighbors(r):
    out = []
    for o in (r["ord"] - 1, r["ord"] + 1):
        n = core.q1("select text, page, section from chunks where doc_id=? and ord=?", (r["doc_id"], o))
        out.append(n["text"][:300] if n and n["page"] == r["page"] else None)
    return out


def _best_sentence(text, core):
    sents = re.split(r"(?<=[.;])\s+", text)
    return max(sents, key=lambda s: _cov(core, s)) if sents else text


DUR = re.compile(r"(?:within\s+)?(\d+)[\s-]*(?:calendar[\s-]*)?days?", re.I)
OVERRIDE = re.compile(r"overrid|supersed|prevail|specific rule|standard shipments only|notwithstanding", re.I)


def _evidence(c, core, d_by_id):
    r = c["row"]
    d = d_by_id.get(r["doc_id"]) or core_doc(r["doc_id"])
    prev, nxt = _neighbors(r)
    return _cite(d, r["page"], json.loads(r["bbox_json"]), {
        "section": r["section"], "clause": r["clause"], "kind": r["kind"], "passage": r["text"][:900],
        "key_sentence": _best_sentence(r["text"], core)[:400], "before": prev, "after": nxt,
        "coverage": round(c["cov"], 2), "score": round(c["rank"], 3)})


def core_doc(doc_id):
    return core.q1("select * from documents where id=?", (doc_id,))


# ------------------------------------------------------------------ party / GSTIN answers
def _rel(s, kw, filename):
    k = kw[:-1] if kw.endswith("s") and len(kw) > 4 else kw
    v = (s.get("vendor") or {}).get("value", "")
    if any(t.startswith(k) for t in toks(v)):
        return 1.0
    rows = s.get("line_items") or []
    if not rows:
        return 0.0
    n = sum(1 for r in rows if any(t.startswith(k) for t in toks(r.get("description") or "")))
    return n / len(rows)


def _norm_name(x):
    return " ".join(toks(x))


def party_answer(firm_id, client_id, question, doc_id=None):
    rows = core.q("select d.*, e.structured_json from documents d join extractions e on e.doc_id=d.id "
                  "where d.client_id=? and d.firm_id=? and d.status='ready'" + (" and d.id=?" if doc_id else ""),
                  [client_id, firm_id] + ([doc_id] if doc_id else []))
    docs = [(d, json.loads(d["structured_json"])) for d in rows]
    inv = [(d, s) for d, s in docs if s.get("doc_type") in ("invoice", "credit_note") and s.get("vendor")]
    regs = [(d, s) for d, s in docs if s.get("doc_type") == "registration"]
    kws = [t for t in core_tokens(question) if t not in ROLE_WORDS]
    if kws:
        sel = []
        for d, s in inv:
            best = max(_rel(s, kw, d["filename"]) for kw in kws)
            if best >= 0.5:
                sel.append((d, s))
    else:
        sel = inv
    q = question.lower()
    want_mfr = "manufactur" in q
    want_gst = "gstin" in q or "gst number" in q
    want_buyer = bool(re.search(r"bill(ed)?[- ]to|buyer", q))
    want_sup = bool(re.search(r"suppl|vendor|seller|sold", q)) or not (want_mfr or want_buyer)
    items, parties, evidence = [], [], []

    def item(label, field, d, extra=None):
        it = {"label": label, "value": field["value"] if field else None}
        if field:
            it["citation"] = _cite(d, field["page"], field.get("bbox"), {"anchor": field.get("anchor")})
            evidence.append({**it["citation"], "passage": field.get("anchor"), "section": label, "kind": "field"})
        if extra:
            it.update(extra)
        items.append(it)

    for d, s in sel:
        gs = s.get("supplier_gstin")
        mf = s.get("manufacturer")
        card = {"document": d["filename"], "doc_id": d["id"], "doc_type": s["doc_type"],
                "bill_to": (s.get("buyer") or {}).get("value"), "seller": (s.get("vendor") or {}).get("value"),
                "manufacturer": mf["value"] if mf else None}
        if want_sup:
            item("Supplier / seller (billed from)", s["vendor"], d, {"document": d["filename"]})
        if want_buyer:
            item("Bill-to party (buyer)", s.get("buyer"), d, {"document": d["filename"]})
        if want_gst and want_sup and not want_mfr or (want_gst and not want_mfr and not want_buyer):
            if gs:
                flags = {} if gs["format_valid"] else {"needs_review": True, "note": gs["warning"], "suggested_value": gs.get("suggested_value")}
                item("Supplier GSTIN as printed on the invoice", {"value": gs["value"], "page": gs["page"], "bbox": gs["bbox"], "anchor": gs["anchor"]}, d,
                     {"document": d["filename"], **flags})
            else:
                items.append({"label": "Supplier GSTIN", "value": None, "document": d["filename"], "note": "Not stated on this document."})
        if want_mfr:
            if mf:
                item("Manufacturer (named on the invoice's consignee/reference block)", mf, d, {"document": d["filename"]})
                card["gst_registrant"] = None
                match = next(((rd, rs) for rd, rs in regs if rs["registrant"]["legal_name"] and
                              _norm_name(rs["registrant"]["legal_name"]["value"]) in (_norm_name(mf["value"]),) or
                              (rs["registrant"]["trade_name"] and _norm_name(rs["registrant"]["trade_name"]["value"]) == _norm_name(mf["value"]))), None)
                if match:
                    rd, rs = match
                    g = rs["registrant"]["gstin"]
                    reg_name = rs["registrant"]["legal_name"]
                    item("GST registrant (registration document)", reg_name, rd, {"document": rd["filename"]})
                    if g:
                        flags = {} if g["format_valid"] else {"needs_review": True, "note": g["warning"], "suggested_value": g.get("suggested_value")}
                        item("Manufacturer GSTIN (from its registration)", {"value": g["value"], "page": g["page"], "bbox": g["bbox"], "anchor": g["anchor"]}, rd,
                             {"document": rd["filename"], **flags})
                    card["gst_registrant"] = reg_name["value"]
                elif want_gst:
                    same = _norm_name(mf["value"]) == _norm_name((s.get("vendor") or {}).get("value", ""))
                    items.append({"label": "Manufacturer GSTIN", "value": None, "document": d["filename"],
                                  "note": "Not established: no registration document for this manufacturer in this workspace." +
                                          (" The invoice names the manufacturer as the same name as the supplier, but that is not a registration." if same else "")})
            else:
                items.append({"label": "Manufacturer", "value": None, "document": d["filename"], "note": "No manufacturer stated on this document."})
        parties.append(card)
    if not sel:
        return None
    lines = []
    for it in items:
        if it["value"]:
            flag = "  [NEEDS REVIEW - see note]" if it.get("needs_review") else ""
            lines.append(f"- {it['label']}: {it['value']} ({it.get('document')}, p.{it['citation']['page']}){flag}")
        else:
            lines.append(f"- {it['label']}: not established - {it.get('note')} ({it.get('document')})")
    return {"status": "answered", "mode": "parties", "answer": "\n".join(lines), "items": items, "parties": parties,
            "evidence": evidence, "conflicts": []}


# ------------------------------------------------------------------ main entry
def ask(user_firm_id, client_id, question, doc_id=None):
    t0 = time.time()
    version = core.ws_version(client_id)
    key, raw = CACHE.key(user_firm_id, client_id, doc_id, question, version)
    hit = CACHE.get(key)
    if hit:
        hit["cache"] = {"hit": True, "key": key, "workspace_version": version, "ms": round((time.time() - t0) * 1000, 1)}
        return hit
    res = None
    if ROLE_RE.search(question):
        res = party_answer(user_firm_id, client_id, question, doc_id)
    if res is None:
        res = _retrieval_answer(user_firm_id, client_id, question, doc_id)
    res["question"] = question
    res["scope"] = doc_id or "all ready documents in this client workspace"
    CACHE.put(key, res)
    res = copy.deepcopy(res)
    res["cache"] = {"hit": False, "key": key, "workspace_version": version, "ms": round((time.time() - t0) * 1000, 1)}
    return res


def _retrieval_answer(firm_id, client_id, question, doc_id):
    parts = [x for x in re.split(r"\?\s*", question) if len(core_tokens(x)) >= 2] or [question]
    good, best_cov, seen = [], 0.0, set()
    for part in parts:                      # compound questions: retrieve per sub-question, then merge
        ct = core_tokens(part)
        cands, bc = retrieve(firm_id, client_id, part, doc_id)
        best_cov = max(best_cov, bc)
        need = 0.6 if len(ct) >= 3 else 0.99
        for c in [c for c in cands if c["cov"] >= need][:3]:
            if c["row"]["id"] not in seen:
                seen.add(c["row"]["id"])
                good.append(c)
    core_t = core_tokens(question)
    need = 0.6
    if not good:
        return {"status": "not_found", "mode": "retrieval", "answer": "Not found in the indexed documents.",
                "evidence": [], "conflicts": [], "note": f"Best passage matched only {round(best_cov*100)}% of the question's key terms (threshold {int(need*100)}%)."}
    d_by_id = {}
    ev = [_evidence(c, core_tokens(parts[0]), d_by_id) for c in good[:6]]
    conflicts, vals = [], {}
    for e in ev:
        for m in DUR.finditer(e["passage"]):
            vals.setdefault(m.group(1), []).append(e)
    answer = f"Best match - {ev[0]['filename']}, p.{ev[0]['page']}, {ev[0]['section']}: \"{ev[0]['key_sentence']}\""
    if len(vals) > 1 and re.search(r"claim|deadline|within|received|days", question, re.I):
        why = next((e["key_sentence"] for e in ev if OVERRIDE.search(e["passage"])), None)
        for v, es in vals.items():
            conflicts.append({"value": f"{v} days", "citations": [{k: e[k] for k in ("filename", "page", "section", "link", "key_sentence")} for e in es]})
        answer = ("Passages in the indexed documents give different periods: " + "; ".join(
            f"{v} days ({es[0]['filename']} p.{es[0]['page']}, {es[0]['section']})" for v, es in vals.items()) +
                  ". Do not pick one without checking which rule applies to the shipment type." +
                  (f" The more specific rule states: \"{why}\"" if why else ""))
    notice = next((e for e in ev if re.search(r"does not (change|state)", e["passage"], re.I)), None)
    if notice:
        answer += f"\nNote: {notice['filename']} p.{notice['page']} says it does not state/change the deadline: \"{_best_sentence(notice['passage'], ['deadline'])[:200]}\""
    return {"status": "answered", "mode": "retrieval", "answer": answer, "evidence": ev, "conflicts": conflicts}
