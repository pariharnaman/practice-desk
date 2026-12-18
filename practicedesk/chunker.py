"""Clause / row / block level chunking with parent-section context."""
import re
from collections import Counter

SEC_RE = re.compile(r"^(\d{1,2})\.\s+[A-Z]")
CLAUSE_RE = re.compile(r"^(\d{1,2}\.\d{1,2})\s+[A-Z]")
MAX_CHARS = 900


def _norm(t):
    return re.sub(r"\d+", "#", t.lower()).strip()


def chunk_document(pages, doc_title=""):
    n = len(pages)
    boiler = set()
    if n >= 3:
        cnt = Counter()
        for p in pages:
            for k in {_norm(l["text"]) for l in p["lines"]}:
                cnt[k] += 1
        boiler = {k for k, v in cnt.items() if v >= max(3, 0.4 * n)}
    chunks, ordn = [], 0
    for p in pages:
        section, cur = doc_title, None
        prev_bottom, last_h = None, None

        def flush():
            nonlocal cur, ordn
            if cur and cur["lines"]:
                text = " ".join(l["text"].replace(" | ", "  ") for l in cur["lines"])
                bb = [min(l["bbox"][0] for l in cur["lines"]), min(l["bbox"][1] for l in cur["lines"]),
                      max(l["bbox"][2] for l in cur["lines"]), max(l["bbox"][3] for l in cur["lines"])]
                chunks.append({"ord": ordn, "page": p["page"], "section": cur["section"], "clause": cur.get("clause"),
                               "kind": cur["kind"], "text": text, "bbox": bb})
                ordn += 1
            cur = None

        for ln in p["lines"]:
            t = ln["text"]
            if _norm(t) in boiler:
                continue
            h = ln["bbox"][3] - ln["bbox"][1]
            gap = (ln["bbox"][1] - prev_bottom) if prev_bottom is not None else 0
            prev_bottom = ln["bbox"][3]
            if SEC_RE.match(t):
                flush()
                section = t.strip()
                cur = {"section": section, "kind": "clause", "lines": [ln]}
                continue
            if CLAUSE_RE.match(t):
                flush()
                cur = {"section": section, "clause": CLAUSE_RE.match(t).group(1), "kind": "clause", "lines": [ln]}
                continue
            if len(ln["segments"]) >= 3:          # table row -> one chunk per row
                flush()
                cur = {"section": section + " (table)", "kind": "row", "lines": [ln]}
                flush()
                continue
            if cur is None or cur["kind"] == "row" or gap > 1.8 * max(h, 0.008) or sum(len(l["text"]) for l in cur["lines"]) > MAX_CHARS:
                flush()
                cur = {"section": section, "clause": cur.get("clause") if cur else None, "kind": "block", "lines": []}
            cur["lines"].append(ln)
        flush()
    return chunks
