"""Repeatable checks. Run: python -m pytest -q   (uses temp DB; jobs drained inline, deterministic)."""
import io
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ["BACKOFF_BASE"] = "0.05"
from practicedesk import core, qa, seed          # noqa: E402
from practicedesk.app import create_app           # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.dirname(__file__)), "fixtures")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    app = create_app(str(tmp_path_factory.mktemp("d")), start_workers=False)
    seed.seed()
    assert core.drain(300)
    return app


def login(app, email):
    c = app.test_client()
    assert c.post("/api/login", json={"email": email, "password": "demo-pass-123"}).status_code == 200
    return c


def cid(name):
    return core.q1("select id from clients where name like ?", (name + "%",))["id"]


def fx(n):
    return open(os.path.join(FIX, n), "rb").read()


def test_01_extraction_rows_and_total_reconcile(env):
    c = login(env, "priya@sharma.example")
    d = [x for x in c.get(f"/api/clients/{cid('Juniper')}/documents").json["documents"] if "steel_tax" in x["filename"]][0]
    ex = c.get(f"/api/clients/{cid('Juniper')}/documents/{d['id']}/extraction").json
    s = ex["structured"]
    assert len(s["line_items"]) == 30 and s["totals"]["printed_total"]["amount"] == 112406.8
    assert all(r["amount"] is not None for r in s["line_items"]) and all(ch["ok"] for ch in s["reconciliation"])
    assert s["line_items"][0]["source"]["page"] == 1 and len(s["line_items"][0]["source"]["bbox"]) == 4


def test_02_mismatch_reported_not_corrected(env):
    c = login(env, "priya@sharma.example")
    d = [x for x in c.get(f"/api/clients/{cid('Juniper')}/documents").json["documents"] if "timber" in x["filename"]][0]
    ex = c.get(f"/api/clients/{cid('Juniper')}/documents/{d['id']}/extraction").json
    assert ex["structured"]["totals"]["printed_total"]["amount"] == 273877.48       # printed value untouched
    assert any(w["type"] == "total_mismatch" for w in ex["warnings"])
    assert any(w["type"] == "gstin_format" for w in ex["warnings"])                # OCR'd GSTIN flagged, not guessed


def test_03_buried_clause_found_with_page(env):
    r = qa.ask(core.q1("select id from firms where name like 'Kaveri%'")["id"], cid("Cedar"), "What is the claim deadline for a delayed temperature-controlled shipment?")
    top = r["evidence"][0]
    assert top["page"] == 13 and "14 calendar days" in top["passage"] and "Schedule C" in top["section"]


def test_04_unanswerable_query_says_not_found(env):
    r = qa.ask(core.q1("select id from firms where name like 'Kaveri%'")["id"], cid("Cedar"), "What is the notice period for terminating the lease?")
    assert r["status"] == "not_found" and "Not found in the indexed documents" in r["answer"]


def test_05_steel_answers_differ_per_workspace_and_roles_separated(env):
    fa = core.q1("select id from firms where name like 'Sharma%'")["id"]
    j = qa.ask(fa, cid("Juniper"), "Who supplied our steel?")
    m = qa.ask(fa, cid("Meridian"), "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer?")
    assert "Northforge Steelworks" in j["answer"] and "Rivetlane" not in j["answer"]
    assert "Rivetlane Metals Distribution" in m["answer"] and "Arcbeam Rolling Works" in m["answer"] and "Northforge" not in m["answer"]
    docs = {i["citation"]["filename"] for i in m["items"] if i.get("citation")}
    assert any("registration" in d for d in docs) and any("distributor" in d for d in docs)     # cited separately


def test_06_dedupe_same_bytes_and_same_name_different_bytes(env):
    fa = core.q1("select id from firms where name like 'Sharma%'")["id"]
    lab = cid("OCR Lab")
    d1, dup1 = core.add_document(fa, lab, "inv.pdf", fx("ocr_00_text_invoice.pdf"))
    d2, dup2 = core.add_document(fa, lab, "renamed.pdf", fx("ocr_00_text_invoice.pdf"))
    d3, dup3 = core.add_document(fa, lab, "inv.pdf", fx("juniper_03_safety_footwear_invoice.pdf"))   # same name, new bytes
    assert not dup1 and dup2 and d1["id"] == d2["id"] and not dup3 and d3["id"] != d1["id"]
    core.drain(60)
    n = core.q1("select count(*) c from chunks where doc_id=?", (d1["id"],))["c"]
    core.drain(5)
    assert core.q1("select count(*) c from documents where client_id=? and sha256=?", (lab, d1["sha256"]))["c"] == 1
    assert core.q1("select count(*) c from chunks where doc_id=?", (d1["id"],))["c"] == n


def test_07_transient_failure_retried_and_index_stage_checkpoint(env):
    fa = core.q1("select id from firms where name like 'Sharma%'")["id"]
    lab = cid("OCR Lab")
    d, _ = core.add_document(fa, lab, "t.png", fx("ocr_01_scanned_invoice.png"), sim="index_transient")
    core.run_one()                                                    # attempt 1: extraction ok, indexing fails transiently
    r = core.q1("select * from documents where id=?", (d["id"],))
    assert r["status"] == "queued" and r["stage_done"] == "extracted" and "transient (indexing)" in r["error"]
    time.sleep(0.2)
    core.drain(60)
    r = core.q1("select * from documents where id=?", (d["id"],))
    assert r["status"] == "ready" and r["attempts"] == 2             # retry skipped re-extraction, finished indexing
    assert core.q1("select count(*) c from chunks where doc_id=?", (d["id"],))["c"] > 0


def test_08_corrupt_file_fails_in_extraction_without_blocking_others(env):
    fa = core.q1("select id from firms where name like 'Sharma%'")["id"]
    lab = cid("OCR Lab")
    bad, _ = core.add_document(fa, lab, "bad.pdf", fx("ocr_04_corrupted_expected_failure.pdf"))
    good, _ = core.add_document(fa, lab, "good.jpg", fx("ocr_03_timber_handwritten_rotated.jpg"))
    core.drain(120)
    b = core.q1("select * from documents where id=?", (bad["id"],))
    g = core.q1("select * from documents where id=?", (good["id"],))
    assert b["status"] == "failed" and b["failed_stage"] == "extraction" and b["attempts"] == 1   # permanent: no retry loop
    assert g["status"] == "ready"


def test_09_upload_validation(env):
    fa = core.q1("select id from firms where name like 'Sharma%'")["id"]
    with pytest.raises(core.UploadError) as e:
        core.add_document(fa, cid("OCR Lab"), "x.pdf", b"MZ not a pdf")
    assert e.value.code == 415
    with pytest.raises(core.UploadError) as e:
        core.add_document(fa, cid("OCR Lab"), "x.pdf", b"%PDF-" + b"0" * (core.CFG["MAX_BYTES"] + 1))
    assert e.value.code == 413


def test_10_access_control(env):
    jun, mer = cid("Juniper"), cid("Meridian")
    arjun, kav = login(env, "arjun@sharma.example"), login(env, "rohan@kaveri.example")
    assert arjun.get(f"/api/clients/{jun}/documents").status_code == 200
    assert arjun.get(f"/api/clients/{mer}/documents").status_code == 403           # same firm, unassigned
    assert arjun.post(f"/api/clients/{mer}/chat", json={"question": "who supplied steel"}).status_code == 403
    assert kav.get(f"/api/clients/{jun}/documents").status_code == 404             # other firm
    did = core.q1("select id from documents where client_id=?", (jun,))["id"]
    for url in (f"/api/clients/{jun}/documents/{did}/extraction", f"/api/clients/{jun}/documents/{did}/pages/1/image",
                f"/api/clients/{jun}/documents/{did}/file", f"/api/clients/{jun}/export.json", f"/api/clients/{jun}/search?q=steel", f"/api/clients/{jun}/chat"):
        assert kav.get(url).status_code == 404 and arjun.get(url.replace(str(jun), str(mer))).status_code in (403, 404)
    # doc of Juniper requested through Meridian URL by an owner of the same firm -> not found
    prya = login(env, "priya@sharma.example")
    assert prya.get(f"/api/clients/{mer}/documents/{did}/extraction").status_code == 404


def test_11_signup_creates_isolated_firm(env):
    c = env.test_client()
    assert c.post("/api/signup", json={"firm_name": "Solo", "email": "solo@x.example", "password": "longpassword1"}).status_code == 200
    me = c.get("/api/me").json
    assert me["clients"] == [] and me["firm"]["name"] == "Solo"
    assert c.get(f"/api/clients/{cid('Juniper')}/documents").status_code == 404


def test_12_cache_reuse_and_invalidation_on_new_ready_doc(env):
    fa = core.q1("select id from firms where name like 'Sharma%'")["id"]
    mer = cid("Meridian")
    qq = "Who supplied our steel?"
    a = qa.ask(fa, mer, qq)
    b = qa.ask(fa, mer, qq)
    assert not a["cache"]["hit"] and b["cache"]["hit"] and a["cache"]["key"] == b["cache"]["key"]
    other = qa.ask(fa, cid("Juniper"), qq)                          # same text, other workspace -> different key
    assert other["cache"]["key"] != a["cache"]["key"]
    core.add_document(fa, mer, "newsteel.pdf", fx("juniper_01_steel_tax_invoice.pdf"))
    mid = qa.ask(fa, mer, qq)
    assert mid["cache"]["hit"] and mid["cache"]["workspace_version"] == a["cache"]["workspace_version"]   # not ready yet -> still same index
    core.drain(60)
    c2 = qa.ask(fa, mer, qq)
    assert not c2["cache"]["hit"] and c2["cache"]["workspace_version"] > a["cache"]["workspace_version"]  # new doc ready -> bypass
    assert "Northforge" in c2["answer"]


def test_13_chat_history_is_per_client(env):
    c = login(env, "priya@sharma.example")
    c.post(f"/api/clients/{cid('Juniper')}/chat", json={"question": "who supplied timber"})
    assert c.get(f"/api/clients/{cid('Juniper')}/chat").json["messages"]
    assert c.get(f"/api/clients/{cid('Meridian')}/chat").json["messages"] == [] or all("timber" not in str(m) for m in c.get(f"/api/clients/{cid('Meridian')}/chat").json["messages"])


def test_14_other_firm_queries_while_upload_processing(env):
    fb = core.q1("select id from firms where name like 'Kaveri%'")["id"]
    fa = core.q1("select id from firms where name like 'Sharma%'")["id"]
    core.add_document(fa, cid("OCR Lab"), "slow.png", fx("ocr_02_timber_handwritten_page.png"), sim="slow")
    d = core.claim()                                                # now 'processing' in Firm A
    assert d is not None and d["status"] == "processing"
    r = qa.ask(fb, cid("Cedar"), "What is the claim deadline for a delayed temperature-controlled shipment?")
    assert r["status"] == "answered"                                # Firm B unaffected by Firm A's in-flight job
    core._set_failed_or_retry(d, "extraction", "test cleanup", True)
