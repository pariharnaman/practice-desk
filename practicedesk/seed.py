"""Seed two independent firms, four workspaces, memberships and demo documents."""
import os
from werkzeug.security import generate_password_hash
from . import core

PW = os.environ.get("DEMO_PASSWORD", "demo-pass-123")
FIX = os.path.join(os.path.dirname(os.path.dirname(__file__)), "fixtures")


def seed(load_docs=True):
    if core.q1("select 1 from firms limit 1"):
        return False
    h = generate_password_hash(PW)
    with core.tx() as c:
        fa = c.execute("insert into firms(name) values('Sharma & Associates (Firm A)')").lastrowid
        fb = c.execute("insert into firms(name) values('Kaveri Practice (Firm B)')").lastrowid
        def user(email, name, fid, role):
            return c.execute("insert into users(email,name,pw_hash,firm_id,role) values(?,?,?,?,?)", (email, name, h, fid, role)).lastrowid
        owner_a = user("priya@sharma.example", "Priya (owner, Firm A)", fa, "owner")
        arjun = user("arjun@sharma.example", "Arjun (accountant, Firm A: Juniper only)", fa, "accountant")
        meera = user("meera@sharma.example", "Meera (accountant, Firm A: Meridian only)", fa, "accountant")
        rohan = user("rohan@kaveri.example", "Rohan (owner, Firm B)", fb, "owner")
        jun = c.execute("insert into clients(firm_id,name) values(?,?)", (fa, "Juniper Transit")).lastrowid
        mer = c.execute("insert into clients(firm_id,name) values(?,?)", (fa, "Meridian Venue Works")).lastrowid
        lab = c.execute("insert into clients(firm_id,name) values(?,?)", (fa, "OCR Lab (recovery demos)")).lastrowid
        ced = c.execute("insert into clients(firm_id,name) values(?,?)", (fb, "Cedar Fulfilment")).lastrowid
        for u_, c_ in ((arjun, jun), (meera, mer), (arjun, lab)):
            c.execute("insert into assignments values(?,?)", (u_, c_))
    if load_docs:
        plan = {jun: ["juniper_01_steel_tax_invoice.pdf", "juniper_02_timber_handwritten_scan.pdf", "juniper_03_safety_footwear_invoice.pdf"],
                mer: ["meridian_01_steel_distributor_invoice.pdf", "meridian_02_credit_note.pdf", "meridian_03_manufacturer_registration_scan.pdf", "meridian_04_GST_register.pdf"],
                ced: ["cedar_01_cold_chain_service_notice.pdf", "cedar_02_vendor_agreement_24_pages.pdf", "cedar_03_mixed_packet_receiving_log.pdf"]}
        for cid, files in plan.items():
            fid = core.q1("select firm_id from clients where id=?", (cid,))["firm_id"]
            for f in files:
                core.add_document(fid, cid, f, open(os.path.join(FIX, f), "rb").read())
    return True
