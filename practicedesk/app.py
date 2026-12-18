"""Flask API + static UI. All authorisation is enforced here, server-side, on every route."""
import json
import os
import secrets
import time

from flask import Flask, abort, jsonify, request, send_file, session, send_from_directory
from werkzeug.security import check_password_hash, generate_password_hash
from PIL import Image, ImageDraw
import io
import subprocess

from . import core, qa

FIXTURES = os.path.join(os.path.dirname(os.path.dirname(__file__)), "fixtures")


def create_app(data_dir=None, start_workers=True):
    app = Flask(__name__, static_folder="static", static_url_path="/static")
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or secrets.token_hex(16)
    app.config["MAX_CONTENT_LENGTH"] = core.CFG["MAX_BYTES"] * 10
    core.init(data_dir)
    core.recover_on_start()
    if start_workers:
        core.start_workers()

    def me():
        uid = session.get("uid")
        u = core.q1("select * from users where id=?", (uid,)) if uid else None
        if not u:
            abort(401, "Not signed in")
        return u

    def client_for(cid, write=False):
        """Firm boundary (404 across firms) then client boundary (403 if unassigned)."""
        u = me()
        c = core.q1("select * from clients where id=?", (cid,))
        if not c or c["firm_id"] != u["firm_id"]:
            abort(404, "No such client workspace")
        if u["role"] not in ("owner", "admin"):
            if not core.q1("select 1 from assignments where user_id=? and client_id=?", (u["id"], cid)):
                abort(403, "You are not assigned to this client workspace")
        return u, c

    def doc_for(cid, did):
        u, c = client_for(cid)
        d = core.q1("select * from documents where id=? and client_id=? and firm_id=?", (did, cid, u["firm_id"]))
        if not d:
            abort(404, "No such document in this workspace")
        return u, c, d

    @app.errorhandler(Exception)
    def err(e):
        code = getattr(e, "code", 500)
        if not isinstance(code, int):
            code = 500
        msg = getattr(e, "description", None) or str(e)
        if code == 500:
            app.logger.exception(e)
            msg = "Internal error"
        return jsonify({"error": msg}), code

    def doc_json(d):
        r = {k: d[k] for k in ("id", "filename", "status", "stage", "failed_stage", "error", "attempts", "page_count", "size", "kind", "client_id")}
        r["sha256"] = d["sha256"][:12]
        r["created_at"] = d["created_at"]
        r["failure_in"] = d["failed_stage"] if d["status"] == "failed" else None
        return r

    @app.get("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/api/health")
    def health():
        return {"ok": True, "queued": core.q1("select count(*) c from documents where status='queued'")["c"],
                "processing": core.q1("select count(*) c from documents where status='processing'")["c"],
                "cache": {"hits": qa.CACHE.hits, "misses": qa.CACHE.misses, "entries": len(qa.CACHE.d)}}

    # ---- auth / tenancy
    @app.post("/api/signup")
    def signup():
        b = request.get_json(force=True)
        if not all(b.get(k) for k in ("firm_name", "email", "password")) or len(b["password"]) < 8:
            abort(400, "firm_name, email and a password of 8+ characters are required")
        if core.q1("select 1 from users where email=?", (b["email"].lower(),)):
            abort(409, "Email already registered")
        with core.tx() as c:  # signup ALWAYS creates a new firm; it can never join an existing one
            fid = c.execute("insert into firms(name) values(?)", (b["firm_name"],)).lastrowid
            uid = c.execute("insert into users(email,name,pw_hash,firm_id,role) values(?,?,?,?,'owner')",
                            (b["email"].lower(), b.get("name") or b["email"], generate_password_hash(b["password"]), fid)).lastrowid
        session["uid"] = uid
        return {"ok": True}

    @app.post("/api/login")
    def login():
        b = request.get_json(force=True)
        u = core.q1("select * from users where email=?", ((b.get("email") or "").lower(),))
        if not u or not check_password_hash(u["pw_hash"], b.get("password") or ""):
            abort(401, "Invalid credentials")
        session["uid"] = u["id"]
        return {"ok": True}

    @app.post("/api/logout")
    def logout():
        session.clear()
        return {"ok": True}

    @app.get("/api/me")
    def whoami():
        u = me()
        firm = core.q1("select * from firms where id=?", (u["firm_id"],))
        if u["role"] in ("owner", "admin"):
            cl = core.q("select * from clients where firm_id=? order by id", (u["firm_id"],))
        else:
            cl = core.q("select c.* from clients c join assignments a on a.client_id=c.id where a.user_id=? and c.firm_id=? order by c.id", (u["id"], u["firm_id"]))
        return {"user": {"id": u["id"], "email": u["email"], "name": u["name"], "role": u["role"]},
                "firm": {"id": firm["id"], "name": firm["name"]},
                "clients": [{"id": c["id"], "name": c["name"]} for c in cl]}

    @app.post("/api/clients")
    def make_client():
        u = me()
        if u["role"] not in ("owner", "admin"):
            abort(403, "Only a firm owner/admin can create client workspaces")
        name = (request.get_json(force=True).get("name") or "").strip()
        if not name:
            abort(400, "name required")
        with core.tx() as c:
            cid = c.execute("insert into clients(firm_id,name) values(?,?)", (u["firm_id"], name)).lastrowid
        return {"id": cid, "name": name}, 201

    @app.post("/api/firm/members")
    def add_member():
        u = me()
        if u["role"] not in ("owner", "admin"):
            abort(403, "Only a firm owner/admin can add members")
        b = request.get_json(force=True)
        role = b.get("role", "accountant")
        if role not in ("admin", "accountant", "client") or not b.get("email") or len(b.get("password", "")) < 8:
            abort(400, "email, password (8+) and role in admin|accountant|client required")
        if core.q1("select 1 from users where email=?", (b["email"].lower(),)):
            abort(409, "Email already registered")
        with core.tx() as c:
            uid = c.execute("insert into users(email,name,pw_hash,firm_id,role) values(?,?,?,?,?)",
                            (b["email"].lower(), b.get("name") or b["email"], generate_password_hash(b["password"]), u["firm_id"], role)).lastrowid
        return {"id": uid}, 201

    @app.post("/api/clients/<int:cid>/assign")
    def assign(cid):
        u, c = client_for(cid)
        if u["role"] not in ("owner", "admin"):
            abort(403, "Only a firm owner/admin can assign people")
        uid = request.get_json(force=True).get("user_id")
        tgt = core.q1("select * from users where id=? and firm_id=?", (uid, u["firm_id"]))   # same firm only
        if not tgt:
            abort(404, "No such member in your firm")
        if tgt["role"] == "client":
            core.conn().execute("delete from assignments where user_id=?", (uid,))
        core.conn().execute("insert or ignore into assignments values(?,?)", (uid, cid))
        return {"ok": True}

    @app.get("/api/firm/members")
    def members():
        u = me()
        if u["role"] not in ("owner", "admin"):
            abort(403, "owner/admin only")
        return {"members": [{"id": m["id"], "email": m["email"], "role": m["role"]} for m in core.q("select * from users where firm_id=?", (u["firm_id"],))]}

    # ---- documents
    @app.get("/api/fixtures")
    def fixtures():
        me()
        return {"fixtures": sorted(f for f in os.listdir(FIXTURES) if not f.endswith(".txt"))} if os.path.isdir(FIXTURES) else {"fixtures": []}

    @app.post("/api/clients/<int:cid>/documents")
    def upload(cid):
        u, c = client_for(cid)
        files = request.files.getlist("files") or request.files.getlist("file")
        if not files:
            abort(400, "No files in 'files' form field")
        sim = request.form.get("simulate")
        if request.args.get("fixture"):
            pass
        out = []
        for f in files:
            try:
                d, dup = core.add_document(u["firm_id"], cid, f.filename, f.read(), sim)
                out.append({**doc_json(d), "duplicate": dup, "accepted": True})
            except core.UploadError as e:
                out.append({"filename": f.filename, "accepted": False, "error": str(e), "http_status": e.code})
        return {"documents": out}, 202

    @app.post("/api/clients/<int:cid>/documents/from-fixture")
    def from_fixture(cid):
        u, c = client_for(cid)
        b = request.get_json(force=True)
        name = os.path.basename(b.get("name", ""))
        path = os.path.join(FIXTURES, name)
        if not os.path.isfile(path):
            abort(404, "No such fixture")
        try:
            d, dup = core.add_document(u["firm_id"], cid, name, open(path, "rb").read(), b.get("simulate"))
        except core.UploadError as e:
            abort(e.code, str(e))
        return {"documents": [{**doc_json(d), "duplicate": dup, "accepted": True}]}, 202

    @app.get("/api/clients/<int:cid>/documents")
    def list_docs(cid):
        u, c = client_for(cid)
        rows = core.q("select * from documents where client_id=? and firm_id=? order by created_at", (cid, u["firm_id"]))
        return {"client": {"id": c["id"], "name": c["name"]}, "workspace_version": core.ws_version(cid), "documents": [doc_json(d) for d in rows]}

    @app.get("/api/clients/<int:cid>/documents/<did>")
    def get_doc(cid, did):
        return doc_json(doc_for(cid, did)[2])

    @app.post("/api/clients/<int:cid>/documents/<did>/retry")
    def retry(cid, did):
        doc_for(cid, did)
        return doc_json(core.retry_document(did))

    @app.delete("/api/clients/<int:cid>/documents/<did>")
    def delete(cid, did):
        u, c, d = doc_for(cid, did)
        if u["role"] == "client":
            abort(403, "Client users cannot delete")
        core.delete_document(did)
        return {"ok": True}

    @app.get("/api/clients/<int:cid>/documents/<did>/extraction")
    def extraction(cid, did):
        u, c, d = doc_for(cid, did)
        e = core.q1("select * from extractions where doc_id=?", (did,))
        if d["status"] != "ready" and not e:
            return {"document": doc_json(d), "pages": [], "structured": None, "warnings": []}
        pages = [{"document_id": did, "page": r["page_no"], "source": r["source"], "rotation": r["rotation"],
                  "transcription": [{"text": l["text"], "bbox": l["bbox"], "confidence": l["conf"]} for l in json.loads(r["lines_json"])]}
                 for r in core.q("select * from pages where doc_id=? order by page_no", (did,))]
        warnings = json.loads(e["warnings_json"]) if e else []
        for w in warnings:
            w["document_id"] = did
        return {"document": doc_json(d), "structured": json.loads(e["structured_json"]) if e else None, "pages": pages, "warnings": warnings}

    @app.get("/api/clients/<int:cid>/documents/<did>/file")
    def original(cid, did):
        u, c, d = doc_for(cid, did)
        return send_file(core.file_path(d), mimetype={"pdf": "application/pdf", "png": "image/png", "jpeg": "image/jpeg"}[d["kind"]], download_name=d["filename"])

    @app.get("/api/clients/<int:cid>/documents/<did>/pages/<int:n>/image")
    def page_image(cid, did, n):
        u, c, d = doc_for(cid, did)
        if d["status"] != "ready" and not d["page_count"]:
            abort(409, "Not processed yet")
        cached = os.path.join(core.pages_dir(did), f"{n}.png")
        if not os.path.exists(cached):
            os.makedirs(core.pages_dir(did), exist_ok=True)
            pre = os.path.join(core.pages_dir(did), f"r{n}")
            subprocess.run(["pdftoppm", "-r", "110", "-f", str(n), "-l", str(n), "-png", "-singlefile", core.file_path(d), pre], check=False, timeout=60)
            if not os.path.exists(pre + ".png"):
                abort(404, "No such page")
            os.replace(pre + ".png", cached)
        im = Image.open(cached).convert("RGB")
        bb = request.args.get("bbox")
        if bb:
            try:
                x0, y0, x1, y1 = [float(x) for x in bb.split(",")]
                W, H = im.size
                dr = ImageDraw.Draw(im, "RGBA")
                pad = 4
                dr.rectangle([x0 * W - pad, y0 * H - pad, x1 * W + pad, y1 * H + pad], fill=(255, 220, 0, 70), outline=(220, 0, 0, 255), width=3)
            except ValueError:
                abort(400, "bad bbox")
        buf = io.BytesIO()
        im.thumbnail((1400, 1800))
        im.save(buf, "PNG")
        buf.seek(0)
        return send_file(buf, mimetype="image/png")

    @app.get("/api/clients/<int:cid>/export.json")
    def export(cid):
        u, c = client_for(cid)
        out = []
        for d in core.q("select * from documents where client_id=? and firm_id=? and status='ready' order by created_at", (cid, u["firm_id"])):
            e = core.q1("select * from extractions where doc_id=?", (d["id"],))
            out.append({"document": doc_json(d), "structured": json.loads(e["structured_json"]), "warnings": json.loads(e["warnings_json"])})
        return {"client": {"id": c["id"], "name": c["name"]}, "documents": out}

    # ---- search / chat (workspace-scoped; stateless answers, per-user-per-client history)
    @app.post("/api/clients/<int:cid>/chat")
    def chat(cid):
        u, c = client_for(cid)
        b = request.get_json(force=True)
        question = (b.get("question") or "").strip()
        if not question or len(question) > 1000:
            abort(400, "question required (max 1000 chars)")
        did = b.get("document_id") or None
        if did and not core.q1("select 1 from documents where id=? and client_id=? and firm_id=?", (did, cid, u["firm_id"])):
            abort(404, "No such document in this workspace")
        res = qa.ask(u["firm_id"], cid, question, did)
        res["client"] = {"id": cid, "name": c["name"]}
        now = time.time()
        with core.tx() as cx:
            cx.execute("insert into chat_messages(user_id,client_id,firm_id,role,content_json,ts) values(?,?,?,?,?,?)", (u["id"], cid, u["firm_id"], "user", json.dumps({"text": question}), now))
            cx.execute("insert into chat_messages(user_id,client_id,firm_id,role,content_json,ts) values(?,?,?,?,?,?)", (u["id"], cid, u["firm_id"], "assistant", json.dumps(res), now))
        return res

    @app.get("/api/clients/<int:cid>/chat")
    def history(cid):
        u, c = client_for(cid)
        rows = core.q("select * from chat_messages where user_id=? and client_id=? and firm_id=? order by id", (u["id"], cid, u["firm_id"]))
        return {"client": {"id": cid, "name": c["name"]}, "messages": [{"role": r["role"], **json.loads(r["content_json"])} for r in rows]}

    @app.get("/api/clients/<int:cid>/search")
    def search(cid):
        u, c = client_for(cid)
        qs = request.args.get("q", "")
        cands, best = qa.retrieve(u["firm_id"], cid, qs, request.args.get("document_id"))
        return {"query": qs, "results": [qa._evidence(x, qa.core_tokens(qs), {}) for x in cands]}

    return app
