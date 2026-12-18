"""Layout-tolerant invoice / registration parser working on extracted lines+segments.

No fixed template: columns are found from the header row's x-positions, parties from
heading segments (+ column position). Every field carries page + bbox + anchor text.
Totals are *reported*, never corrected; mismatches become warnings.
"""
import re

MONEY = re.compile(r"-?\d{1,3}(?:,\d{2,3})+(?:\.\d{1,2})?|-?\d+(?:\.\d{1,2})?")
GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z]\d[Z][A-Z\d]$")
GSTIN_FIND = re.compile(r"\b[A-Z0-9]{14,16}\b")
DATE_RE = re.compile(r"\b(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{4})\b", re.I)
MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}

ROLE_HEADINGS = [
    ("supplier", ("SUPPLIER", "BILLED FROM", "SELLER", "VENDOR")),
    ("buyer", ("BUYER", "BILL TO", "BILLED TO", "CUSTOMER")),
    ("consignee", ("CONSIGNEE", "SHIP TO", "DELIVER TO")),
    ("reference", ("REFERENCE", "DISPATCH")),
]
COLS = [
    ("sku", ("sku", "item code", "code")),
    ("description", ("description", "particulars", "item", "goods")),
    ("hsn", ("hsn",)),
    ("quantity", ("qty", "quantity")),
    ("unit_price", ("unit price", "rate", "price")),
    ("gst", ("gst", "tax %")),
    ("amount", ("amount", "taxable", "total", "value")),
]
STOP_ROW = re.compile(r"^(page subtotal|tax and|subtotal|net taxable|total|amount due|printed total|dispatch notes|igst|cgst|sgst|handling|grand)", re.I)


def num(s):
    s = s.replace(",", "").strip().rstrip(".")
    try:
        return float(s)
    except ValueError:
        return None


def gstin_check(raw):
    """Validate format; never silently 'fix'. Offer an explicit suggestion for OCR look-alikes."""
    raw = (raw or "").strip().upper()
    if GSTIN_RE.match(raw):
        return {"value": raw, "format_valid": True}
    out = {"value": raw, "format_valid": False,
           "warning": "Value does not match the 15-character GSTIN format - verify against the image."}
    conf = {"O": "0", "S": "5", "I": "1", "B": "8", "Z": "2"}
    if len(raw) == 15:
        cand = "".join(conf.get(c, c) if i in (0, 1, 7, 8, 9, 10, 12) else c for i, c in enumerate(raw))
        if GSTIN_RE.match(cand) and cand != raw:
            out["suggested_value"] = cand
            out["warning"] += " Likely OCR confusion (O/S vs 0/5); suggestion is NOT applied."
    return out


def _seg_is_heading(t):
    u = t.strip()
    if len(u) > 40 or u != u.upper() or not any(c.isalpha() for c in u):
        return None
    for role, keys in ROLE_HEADINGS:
        if any(k in u for k in keys):
            return role
    return None


def _anchor(page, line, text=None):
    return {"page": page, "bbox": line["bbox"], "anchor": (text or line["text"])[:160]}


def _parse_parties(pages):
    blocks = {}
    for pg in pages:
        state = {0: None, 1: None}
        for ln in pg["lines"]:
            for sg in ln["segments"]:
                col = 0 if sg["bbox"][0] < 0.5 else 1
                role = _seg_is_heading(sg["text"])
                if role:
                    state[col] = role
                    continue
                role = state[col]
                if not role:
                    continue
                b = blocks.setdefault(role, {})
                m = re.match(r"^([A-Za-z][A-Za-z /.&'-]{1,30}?)\s*:\s*(.+)$", sg["text"])
                if m:
                    key = m.group(1).strip().lower()
                    if key not in b:
                        b[key] = {"value": m.group(2).strip(), "page": pg["page"], "bbox": sg["bbox"], "anchor": sg["text"][:160]}
                elif "name" not in b and not re.search(r"\d{3,}", sg["text"]) and ":" not in sg["text"]:
                    b["name"] = {"value": sg["text"].strip(), "page": pg["page"], "bbox": sg["bbox"], "anchor": sg["text"][:160]}
    return blocks


def _header_cols(ln):
    cols = []
    for sg in ln["segments"]:
        t = sg["text"].lower()
        for role, keys in COLS:
            if any(k in t for k in keys):
                cols.append((role, sg["bbox"][0]))
                break
    roles = {r for r, _ in cols}
    if "description" in roles and len(roles) >= 3:
        return cols
    return None


def _parse_rows(pages):
    rows, header, page_sub = [], None, {}
    summaries = []
    for pg in pages:
        in_table = False
        for ln in pg["lines"]:
            hc = _header_cols(ln)
            if hc:
                header, in_table = hc, True
                continue
            if not in_table or not header:
                if STOP_ROW.match(ln["text"]):
                    summaries.append((pg["page"], ln))
                continue
            if STOP_ROW.match(ln["text"]):
                in_table = False
                summaries.append((pg["page"], ln))
                continue
            if len(ln["segments"]) < 3:
                if re.match(r"^(dispatch|control|settlement|receipt|bank|note)", ln["text"], re.I):
                    in_table = False
                continue
            cells = {}
            for sg in ln["segments"]:
                role = min(header, key=lambda h: abs(h[1] - sg["bbox"][0]))[0]
                cells[role] = (cells.get(role, "") + " " + sg["text"]).strip()
            qty = uom = None
            if "quantity" in cells:
                m = re.match(r"^(-?[\d.,]+)\s*([A-Za-z]+)?$", cells["quantity"])
                if m:
                    qty, uom = num(m.group(1)), m.group(2)
            amount = num(cells["amount"]) if "amount" in cells and MONEY.fullmatch(cells["amount"].replace(",", "").strip() or "x") else None
            if amount is None and "amount" in cells:
                mm = MONEY.findall(cells["amount"])
                amount = num(mm[-1]) if mm else None
            price = num(cells["unit_price"]) if "unit_price" in cells else None
            if amount is None and price is None and qty is None:
                continue
            rows.append({
                "sku": cells.get("sku"), "description": cells.get("description"), "hsn": cells.get("hsn"),
                "quantity": qty, "uom": uom, "unit_price": price, "gst": cells.get("gst"), "amount": amount,
                "source": {"page": pg["page"], "bbox": ln["bbox"], "anchor": ln["text"][:200],
                           "low_confidence": bool(ln["conf"] is not None and ln["conf"] < 70)},
            })
    return rows, summaries


def _money_in(text):
    return [num(x) for x in MONEY.findall(text) if num(x) is not None]


def parse(pages):
    """pages: [{page, lines:[...]}]. Returns structured dict + warnings."""
    warnings = []
    first = pages[0]["lines"] if pages else []
    head_text = " ".join(l["text"] for l in first[:6])
    alltext = "\n".join(l["text"] for p in pages for l in p["lines"])
    title = first[0]["text"] if first else ""
    if re.search(r"credit note", head_text, re.I):
        doc_type = "credit_note"
    elif re.search(r"registration|certificate", title, re.I):
        doc_type = "registration"
    elif re.search(r"invoice|challan|bill", head_text, re.I):
        doc_type = "invoice"
    else:
        doc_type = "other"
    parties = _parse_parties(pages)

    def f(role, *keys):
        b = parties.get(role, {})
        for k in keys:
            if k in b:
                return b[k]
        return None

    out = {"doc_type": doc_type, "title": title[:120]}
    if doc_type == "registration":
        reg = {}
        for pg in pages:
            for ln in pg["lines"]:
                for sg in ln["segments"]:
                    m = re.match(r"^(legal name|trade name|gstin sample|gstin|main activity|constitution)\s*:\s*(.+)$", sg["text"], re.I)
                    if m and m.group(1).lower() not in reg:
                        reg[m.group(1).lower()] = {"value": m.group(2).strip(), "page": pg["page"], "bbox": sg["bbox"], "anchor": sg["text"][:160]}
        g = reg.get("gstin sample") or reg.get("gstin")
        out["registrant"] = {"legal_name": reg.get("legal name"), "trade_name": reg.get("trade name"),
                             "main_activity": reg.get("main activity"),
                             "gstin": ({**gstin_check(g["value"]), **{k: g[k] for k in ("page", "bbox", "anchor")}} if g else None)}
        if out["registrant"]["gstin"] and not out["registrant"]["gstin"]["format_valid"]:
            warnings.append({"type": "gstin_format", "severity": "review", "page": g["page"], "bbox": g["bbox"],
                             "text": g["value"], "message": "Registrant GSTIN failed format check: " + out["registrant"]["gstin"]["warning"]})
        return out, warnings

    sup_name = f("supplier", "legal name", "name")
    out["vendor"] = sup_name
    sg = f("supplier", "gstin sample", "gstin", "gst no", "gstin no")
    out["supplier_gstin"] = ({**gstin_check(sg["value"]), **{k: sg[k] for k in ("page", "bbox", "anchor")}} if sg else None)
    out["buyer"] = f("buyer", "name", "legal name")
    bg = f("buyer", "gstin sample", "gstin")
    out["buyer_gstin"] = ({**gstin_check(bg["value"]), **{k: bg[k] for k in ("page", "bbox", "anchor")}} if bg else None)
    out["consignee"] = f("consignee", "name")
    out["manufacturer"] = f("consignee", "manufacturer") or f("supplier", "manufacturer") or f("reference", "manufacturer")
    if out["supplier_gstin"] and not out["supplier_gstin"]["format_valid"]:
        g = out["supplier_gstin"]
        warnings.append({"type": "gstin_format", "severity": "review", "page": g["page"], "bbox": g["bbox"], "text": g["value"],
                         "message": "Supplier GSTIN failed format check: " + g["warning"]})
    # number, date, currency
    num_f = f("reference", "document no.", "document no", "invoice no", "invoice no.")
    inv_no = {"value": num_f["value"], "page": num_f["page"], "bbox": num_f["bbox"], "anchor": num_f["anchor"]} if num_f else None
    if not inv_no:
        for ln in first[:4]:
            m = re.search(r"invoice[\s|]+(?:no\.?[\s|]*)?([A-Z0-9][A-Z0-9\-/]{3,})", ln["text"], re.I)
            if m:
                inv_no = {"value": m.group(1), "page": 1, "bbox": ln["bbox"], "anchor": ln["text"][:160]}
                break
    out["invoice_number"] = inv_no
    out["date"] = None
    for ln in first[:8]:
        m = DATE_RE.search(ln["text"])
        if m:
            out["date"] = {"value": m.group(0), "iso": f"{m.group(3)}-{MONTHS[m.group(2).lower()[:3]]:02d}-{int(m.group(1)):02d}",
                           "page": 1, "bbox": ln["bbox"], "anchor": ln["text"][:160]}
            break
    out["currency"] = None
    m = re.search(r"\b(INR|USD|EUR|GBP|AED)\b", head_text)
    if m:
        out["currency"] = m.group(1)
    if not out["vendor"] and first:  # "Northbay Supplies | 02 Dec 2026 | Currency" style header
        for ln in first[:4]:
            if DATE_RE.search(ln["text"]):
                out["vendor"] = {"value": ln["segments"][0]["text"], "page": 1, "bbox": ln["bbox"], "anchor": ln["text"][:160]}
                break

    rows, summaries = _parse_rows(pages)
    out["line_items"] = rows
    tot = {"printed_total": None, "subtotal": None, "net_taxable": None, "tax": [], "other_charges": [], "page_subtotals": {}}
    for page, ln in summaries:
        t = ln["text"]
        nums = _money_in(t.split(":", 1)[-1] if ":" in t else t)
        if not nums:
            continue
        src = {"page": page, "bbox": ln["bbox"], "anchor": t[:160]}
        if re.match(r"^page subtotal", t, re.I):
            tot["page_subtotals"][page] = {"amount": nums[0], **src}
        elif re.match(r"^(net taxable)", t, re.I):
            tot["net_taxable"] = {"amount": nums[-1], **src}
        elif re.match(r"^subtotal", t, re.I):
            tot["subtotal"] = {"amount": nums[-1], **src}
        elif re.match(r"^(igst|cgst|sgst|gst)", t, re.I):
            tot["tax"].append({"label": t.split("  ")[0][:40], "amount": nums[-1], **src})
        elif re.match(r"^(handling|freight|carriage|shipping)", t, re.I):
            tot["other_charges"].append({"label": t.split(":")[0][:40], "amount": nums[-1], **src})
        elif re.match(r"^(amount due|printed total|grand total|total)", t, re.I):
            tot["printed_total"] = {"amount": nums[-1], **src}
    # printed total on non-table layouts (e.g. "Printed total: 3,250.00" lying below the table)
    if tot["printed_total"] is None:
        for pg in pages:
            for ln in pg["lines"]:
                if re.search(r"(printed total|amount due|grand total)", ln["text"], re.I) and _money_in(ln["text"]):
                    tot["printed_total"] = {"amount": _money_in(ln["text"])[-1], "page": pg["page"], "bbox": ln["bbox"], "anchor": ln["text"][:160]}
    out["totals"] = tot

    # reconciliation: reported, never corrected
    checks = []
    amts = [r["amount"] for r in rows if r["amount"] is not None]
    rows_sum = round(sum(amts), 2)
    out["rows_sum"] = rows_sum
    for r in rows:
        if r["amount"] is None:
            warnings.append({"type": "missing_amount", "severity": "review", "page": r["source"]["page"], "bbox": r["source"]["bbox"],
                             "message": "Line item has no readable amount (kept as null, not 0)."})
        if r["source"]["low_confidence"]:
            warnings.append({"type": "low_confidence_row", "severity": "review", "page": r["source"]["page"], "bbox": r["source"]["bbox"],
                             "message": "Row read with low OCR confidence - verify values."})
        if r["quantity"] is not None and r["unit_price"] is not None and r["amount"] is not None:
            if abs(r["quantity"] * r["unit_price"] - r["amount"]) > 0.02 * max(1, abs(r["amount"])) and not tot["tax"]:
                pass
    by_page = {}
    for r in rows:
        if r["amount"] is not None:
            by_page[r["source"]["page"]] = round(by_page.get(r["source"]["page"], 0) + r["amount"], 2)
    for pgno, ps in tot["page_subtotals"].items():
        got = by_page.get(pgno, 0.0)
        checks.append({"name": f"page {pgno} rows vs printed page subtotal", "expected": ps["amount"], "actual": got,
                       "diff": round(got - ps["amount"], 2), "ok": abs(got - ps["amount"]) < 0.01})
    base = tot["net_taxable"] or tot["subtotal"]
    if base:
        checks.append({"name": "sum of rows vs printed subtotal/net taxable", "expected": base["amount"], "actual": rows_sum,
                       "diff": round(rows_sum - base["amount"], 2), "ok": abs(rows_sum - base["amount"]) < 0.01})
    if tot["printed_total"]:
        basev = base["amount"] if base else rows_sum
        expect = round(basev + sum(t["amount"] for t in tot["tax"]) + sum(t["amount"] for t in tot["other_charges"]), 2)
        checks.append({"name": "printed total vs " + ("subtotal" if base else "sum of rows") + " + tax + charges",
                       "expected": expect, "actual": tot["printed_total"]["amount"],
                       "diff": round(tot["printed_total"]["amount"] - expect, 2),
                       "ok": abs(tot["printed_total"]["amount"] - expect) < 0.01})
    out["reconciliation"] = checks
    for c in checks:
        if not c["ok"]:
            src = tot["printed_total"] or (base or {})
            warnings.append({"type": "total_mismatch", "severity": "review", "page": src.get("page", 1), "bbox": src.get("bbox"),
                             "message": f"{c['name']}: printed/expected {c['expected']:,.2f} but extracted {c['actual']:,.2f} (diff {c['diff']:+,.2f}). "
                                        "Reported as-is; nothing was corrected."})
    if doc_type in ("invoice", "credit_note") and not rows:
        warnings.append({"type": "no_line_items", "severity": "review", "page": 1, "message": "No table of line items recognised."})
    if doc_type in ("invoice", "credit_note") and not tot["printed_total"]:
        warnings.append({"type": "no_total", "severity": "info", "page": len(pages), "message": "No printed grand total recognised."})
    return out, warnings
