"""Storage, upload/dedupe, background worker (fair, bounded, retrying)."""
import contextlib
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid

from . import chunker, extract, invoice
from .extract import PermanentError, TransientError

CFG = {
    "DATA_DIR": os.environ.get("DATA_DIR", "data"),
    "MAX_BYTES": int(os.environ.get("MAX_BYTES", str(20 * 1024 * 1024))),
    "MAX_DOCS_PER_CLIENT": int(os.environ.get("MAX_DOCS_PER_CLIENT", "50")),
    "WORKERS": int(os.environ.get("WORKERS", "3")),
    "PER_FIRM_LIMIT": int(os.environ.get("PER_FIRM_LIMIT", "2")),   # concurrent jobs one firm may hold
    "OCR_SLOTS": int(os.environ.get("OCR_SLOTS", "2")),             # global heavy-step bound
    "MAX_ATTEMPTS": int(os.environ.get("MAX_ATTEMPTS", "3")),
    "BACKOFF_BASE": float(os.environ.get("BACKOFF_BASE", "1.0")),
    "SIM_SLOW_S": float(os.environ.get("SIM_SLOW_S", "6")),
    "ALLOW_SIM": os.environ.get("ALLOW_SIM", "1") == "1",
}
EXTS = {"pdf": ".pdf", "png": ".png", "jpeg": ".jpg"}

SCHEMA = """
create table if not exists firms(id integer primary key, name text not null);
create table if not exists users(id integer primary key, email text unique not null, name text, pw_hash text not null,
  firm_id integer not null references firms(id), role text not null check(role in('owner','admin','accountant','client')));
create table if not exists clients(id integer primary key, firm_id integer not null references firms(id), name text not null);
create table if not exists assignments(user_id integer not null, client_id integer not null, primary key(user_id, client_id));
create table if not exists documents(id text primary key, firm_id integer not null, client_id integer not null,
  filename text not null, sha256 text not null, size integer, kind text, status text not null, stage text, stage_done text,
  failed_stage text, error text, attempts integer default 0, not_before real default 0, sim text, page_count integer,
  created_at real, updated_at real, unique(client_id, sha256));
create index if not exists doc_q on documents(status, not_before);
create table if not exists pages(doc_id text not null, page_no integer not null, source text, width real, height real,
  rotation integer, lines_json text, primary key(doc_id, page_no));
create table if not exists extractions(doc_id text primary key, structured_json text, warnings_json text);
create table if not exists chunks(id integer primary key autoincrement, doc_id text not null, client_id integer not null,
  firm_id integer not null, ord integer, page integer, section text, clause text, kind text, text text, bbox_json text);
create index if not exists chunk_doc on chunks(doc_id);
create virtual table if not exists chunks_fts using fts5(text, section, tokenize='porter unicode61');
create table if not exists workspace_state(client_id integer primary key, version integer not null default 0);
create table if not exists chat_messages(id integer primary key, user_id integer not null, client_id integer not null,
  firm_id integer not null, role text, content_json text, ts real);
"""

_local = threading.local()
_state = {"path": None}
_ocr_sem = None
_stop = threading.Event()
_threads = []


def init(data_dir=None):
    global _ocr_sem
    if data_dir:
        CFG["DATA_DIR"] = data_dir
    for sub in ("files", "pages"):
        os.makedirs(os.path.join(CFG["DATA_DIR"], sub), exist_ok=True)
    _state["path"] = os.path.join(CFG["DATA_DIR"], "practicedesk.db")
    _ocr_sem = threading.BoundedSemaphore(CFG["OCR_SLOTS"])
    conn().executescript(SCHEMA)


def conn():
    c = getattr(_local, "c", None)
    if c is None or getattr(_local, "path", None) != _state["path"]:
        c = sqlite3.connect(_state["path"], timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("pragma journal_mode=wal")
        c.execute("pragma foreign_keys=on")
        _local.c, _local.path = c, _state["path"]
    return c


@contextlib.contextmanager
def tx():
    c = conn()
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def q(sql, args=()):
    return conn().execute(sql, args).fetchall()


def q1(sql, args=()):
    return conn().execute(sql, args).fetchone()


def file_path(doc):
    return os.path.join(CFG["DATA_DIR"], "files", doc["id"] + EXTS[doc["kind"]])


def pages_dir(doc_id):
    return os.path.join(CFG["DATA_DIR"], "pages", doc_id)


class UploadError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


def add_document(firm_id, client_id, filename, data, sim=None):
    """Validate + store + enqueue. Returns (doc_row, duplicate: bool). Never waits for processing."""
    filename = os.path.basename(filename or "upload")[:200] or "upload"
    if not data:
        raise UploadError("Empty file", 400)
    if len(data) > CFG["MAX_BYTES"]:
        raise UploadError(f"File too large ({len(data)} bytes; limit {CFG['MAX_BYTES']})", 413)
    kind = extract.sniff(data[:16])
    if not kind:
        raise UploadError("Unsupported file type: only PDF, PNG and JPEG are accepted (checked by content, not extension)", 415)
    sha = hashlib.sha256(data).hexdigest()
    dup = q1("select * from documents where client_id=? and sha256=?", (client_id, sha))
    if dup:
        return dup, True
    n = q1("select count(*) c from documents where client_id=?", (client_id,))["c"]
    if n >= CFG["MAX_DOCS_PER_CLIENT"]:
        raise UploadError(f"Workspace already holds {n} files (limit {CFG['MAX_DOCS_PER_CLIENT']})", 409)
    doc_id = uuid.uuid4().hex[:12]
    path = os.path.join(CFG["DATA_DIR"], "files", doc_id + EXTS[kind])
    with open(path, "wb") as f:
        f.write(data)
    now = time.time()
    sim = sim if (sim in ("extract_transient", "index_transient", "slow") and CFG["ALLOW_SIM"]) else None
    try:
        with tx() as c:
            c.execute("insert into documents(id,firm_id,client_id,filename,sha256,size,kind,status,stage,stage_done,attempts,sim,created_at,updated_at)"
                      " values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (doc_id, firm_id, client_id, filename, sha, len(data), kind, "queued", "extraction", "none", 0, sim, now, now))
    except sqlite3.IntegrityError:          # concurrent identical upload won the race
        os.remove(path)
        return q1("select * from documents where client_id=? and sha256=?", (client_id, sha)), True
    return q1("select * from documents where id=?", (doc_id,)), False


def retry_document(doc_id):
    with tx() as c:
        d = c.execute("select * from documents where id=?", (doc_id,)).fetchone()
        if d["status"] != "failed":
            return d
        c.execute("update documents set status='queued', attempts=0, not_before=0, error=null, updated_at=? where id=?", (time.time(), doc_id))
    return q1("select * from documents where id=?", (doc_id,))


def delete_document(doc_id):
    with tx() as c:
        d = c.execute("select * from documents where id=?", (doc_id,)).fetchone()
        _purge_chunks(c, doc_id)
        c.execute("delete from pages where doc_id=?", (doc_id,))
        c.execute("delete from extractions where doc_id=?", (doc_id,))
        c.execute("delete from documents where id=?", (doc_id,))
        _bump(c, d["client_id"])


def _bump(c, client_id):
    c.execute("insert into workspace_state(client_id, version) values(?,1) on conflict(client_id) do update set version=version+1", (client_id,))


def ws_version(client_id):
    r = q1("select version from workspace_state where client_id=?", (client_id,))
    return r["version"] if r else 0


def _purge_chunks(c, doc_id):
    c.execute("delete from chunks_fts where rowid in (select id from chunks where doc_id=?)", (doc_id,))
    c.execute("delete from chunks where doc_id=?", (doc_id,))


# ------------------------------------------------------------------ worker
def recover_on_start():
    """Leases do not survive a restart: anything 'processing' goes back to the queue (work is idempotent)."""
    with tx() as c:
        c.execute("update documents set status='queued', updated_at=? where status='processing'", (time.time(),))


def claim():
    """Fair claim: firm with the fewest running jobs first, then oldest; per-firm concurrency cap."""
    now = time.time()
    with tx() as c:
        running = {r["firm_id"]: r["n"] for r in c.execute("select firm_id, count(*) n from documents where status='processing' group by firm_id")}
        cands = c.execute("select * from documents where status='queued' and not_before<=? order by created_at", (now,)).fetchall()
        cands = [d for d in cands if running.get(d["firm_id"], 0) < CFG["PER_FIRM_LIMIT"]]
        if not cands:
            return None
        d = min(cands, key=lambda d: (running.get(d["firm_id"], 0), d["created_at"]))
        stage = "indexing" if d["stage_done"] == "extracted" else "extraction"
        c.execute("update documents set status='processing', stage=?, attempts=attempts+1, updated_at=? where id=? and status='queued'",
                  (stage, now, d["id"]))
        return c.execute("select * from documents where id=?", (d["id"],)).fetchone()


def _set_failed_or_retry(d, stage, err, permanent):
    with tx() as c:
        cur = c.execute("select attempts from documents where id=?", (d["id"],)).fetchone()
        if cur is None:
            return
        if permanent or cur["attempts"] >= CFG["MAX_ATTEMPTS"]:
            c.execute("update documents set status='failed', failed_stage=?, error=?, updated_at=? where id=?",
                      (stage, str(err)[:500], time.time(), d["id"]))
        else:
            back = CFG["BACKOFF_BASE"] * (2 ** (cur["attempts"] - 1))
            c.execute("update documents set status='queued', stage=?, error=?, not_before=?, updated_at=? where id=?",
                      (stage, f"transient ({stage}): {err}", time.time() + back, time.time(), d["id"]))


def do_extract(d):
    if d["sim"] == "slow":
        time.sleep(CFG["SIM_SLOW_S"])
    if d["sim"] == "extract_transient" and d["attempts"] == 1:
        raise TransientError("simulated transient OCR dependency timeout")
    with _ocr_sem:                           # bound the heavy step globally
        pages, warns = extract.extract(file_path(d), d["kind"], pages_dir(d["id"]))
    structured, w2 = invoice.parse(pages)
    with tx() as c:                          # idempotent: replace whatever a previous attempt wrote
        c.execute("delete from pages where doc_id=?", (d["id"],))
        for p in pages:
            c.execute("insert into pages values(?,?,?,?,?,?,?)",
                      (d["id"], p["page"], p["source"], p["width"], p["height"], p["rotation"], json.dumps(p["lines"])))
        c.execute("insert or replace into extractions values(?,?,?)", (d["id"], json.dumps(structured), json.dumps(warns + w2)))
        c.execute("update documents set stage_done='extracted', page_count=?, updated_at=? where id=?", (len(pages), time.time(), d["id"]))


def do_index(d):
    if d["sim"] == "index_transient" and d["attempts"] == 1:
        raise TransientError("simulated transient index write failure")
    rows = q("select * from pages where doc_id=? order by page_no", (d["id"],))
    pages = [{"page": r["page_no"], "lines": json.loads(r["lines_json"])} for r in rows]
    title = os.path.splitext(d["filename"])[0]
    chunks = chunker.chunk_document(pages, title)
    with tx() as c:                          # chunks + FTS + status flip are ONE transaction: no partial index is ever visible
        _purge_chunks(c, d["id"])
        for ch in chunks:
            cur = c.execute("insert into chunks(doc_id,client_id,firm_id,ord,page,section,clause,kind,text,bbox_json) values(?,?,?,?,?,?,?,?,?,?)",
                            (d["id"], d["client_id"], d["firm_id"], ch["ord"], ch["page"], ch["section"], ch["clause"], ch["kind"], ch["text"], json.dumps(ch["bbox"])))
            c.execute("insert into chunks_fts(rowid, text, section) values(?,?,?)", (cur.lastrowid, ch["text"], ch["section"] or ""))
        c.execute("update documents set status='ready', stage='indexing', error=null, failed_stage=null, updated_at=? where id=?", (time.time(), d["id"]))
        _bump(c, d["client_id"])


def run_one():
    d = claim()
    if not d:
        return False
    stage = d["stage"]
    try:
        if d["stage_done"] != "extracted":
            stage = "extraction"
            do_extract(d)
        stage = "indexing"
        do_index(d)
    except PermanentError as e:
        _set_failed_or_retry(d, stage, e, True)
    except TransientError as e:
        _set_failed_or_retry(d, stage, e, False)
    except Exception as e:                   # unknown -> treat as transient, still bounded by MAX_ATTEMPTS
        _set_failed_or_retry(d, stage, f"{type(e).__name__}: {e}", False)
    return True


def _loop():
    while not _stop.is_set():
        try:
            if not run_one():
                time.sleep(0.25)
        except Exception:
            time.sleep(0.5)


def start_workers(n=None):
    _stop.clear()
    for _ in range(n or CFG["WORKERS"]):
        t = threading.Thread(target=_loop, daemon=True)
        t.start()
        _threads.append(t)


def stop_workers():
    _stop.set()
    for t in _threads:
        t.join(timeout=2)
    _threads.clear()


def drain(timeout=120):
    """Test helper: run jobs inline until nothing is queued/processing."""
    end = time.time() + timeout
    while time.time() < end:
        if not run_one():
            left = q1("select count(*) c from documents where status in('queued','processing')")["c"]
            if left == 0:
                return True
            time.sleep(0.2)
    return False
