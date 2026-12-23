"""Commercial-audit B fixes: owner stamping, board read-only, product/
asset role guards, edit-duplicate guards, line/opp/sample validation,
quote-request resend + price audit, PI/contract guards, library SVG/
random names/folder roles, duplicate warnings, search, soft delete.
"""

import re
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import SessionLocal
from app.main import app
from app.models import (
    AuditLog, Company, Opportunity, Person, Product, Quote, QuoteLineItem,
    Sample, Task, User, UserRole,
)
from app.models.opportunity import OpportunityStage
from app.models.product_asset import ProductAsset
from app.models.quote_request import PriceTier, QuoteRequest
from app.services.passwords import hash_password
from app.services.sessions import COOKIE_NAME, make_session_cookie


def _user(email, role):
    db = SessionLocal()
    u = User(email=email, password_hash=hash_password("password-123"),
             display_name=email.split("@")[0], role=role, is_active=True)
    db.add(u); db.commit(); db.refresh(u); db.close()
    return u


def _client(user):
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.set(COOKIE_NAME, make_session_cookie(user.id))
    return c


@pytest.fixture()
def uploads_dir(tmp_path, monkeypatch):
    target = tmp_path / "uploads"
    monkeypatch.setattr(settings, "uploads_dir", str(target))
    return target


def _company_opp(owner_id=None, name="Acme"):
    db = SessionLocal()
    c = Company(name=name, website="https://acme.example",
                owner_user_id=owner_id)
    db.add(c); db.flush()
    o = Opportunity(company_id=c.id, title="Deal", owner_user_id=owner_id)
    db.add(o); db.commit(); db.refresh(c); db.refresh(o); db.close()
    return c, o


# ---- 1. owner stamping ----

def test_manual_create_stamps_owner(client):
    sales = _user("s1@example.com", UserRole.SALES)
    c = _client(sales)
    comp = c.post("/api/companies", json={"name": "Own Co"}).json()
    assert comp["owner_user_id"] == sales.id
    person = c.post("/api/people", json={
        "company_id": comp["id"], "name": "P", "email": "p@own.example"}).json()
    assert person["owner_user_id"] == sales.id
    opp = c.post("/api/opportunities", json={
        "company_id": comp["id"], "title": "D"}).json()
    assert opp["owner_user_id"] == sales.id
    task = c.post("/api/tasks", json={"title": "T"}).json()
    assert task["owner_user_id"] == sales.id
    quote = c.post("/api/quotes", json={"quote_number": "Q-OWN-1"}).json()
    assert quote["owner_user_id"] == sales.id
    sample = c.post("/api/samples", json={
        "opportunity_id": opp["id"], "product_name": "W"}).json()
    assert sample["owner_user_id"] == sales.id
    # page forms too
    r = c.post("/companies/new", data={"name": "Page Co"},
               follow_redirects=False)
    assert r.status_code == 303
    db = SessionLocal()
    assert db.query(Company).filter_by(name="Page Co").first().owner_user_id == sales.id
    db.close()


def test_quote_sample_inherit_opp_owner(client):
    owner = _user("owner@example.com", UserRole.SALES)
    other = _user("other@example.com", UserRole.SALES)
    _comp, opp = _company_opp(owner_id=owner.id)
    c = _client(other)
    quote = c.post("/api/quotes", json={
        "opportunity_id": opp.id, "quote_number": "Q-INH-1"}).json()
    assert quote["owner_user_id"] == owner.id
    sample = c.post("/api/samples", json={
        "opportunity_id": opp.id, "product_name": "W"}).json()
    assert sample["owner_user_id"] == owner.id
    # one-click from opportunity
    r = _client(owner).post(f"/opportunities/{opp.id}/quote", follow_redirects=False)
    assert r.status_code == 303
    db = SessionLocal()
    qid = int(r.headers["location"].split("/")[2])
    assert db.get(Quote, qid).owner_user_id == owner.id
    db.close()


def test_task_form_staff_dropdown(client):
    sales = _user("s2@example.com", UserRole.SALES)
    mgr = _user("m2@example.com", UserRole.MANAGER)
    c = _client(sales)
    page = c.get("/tasks/new")
    assert 'name="owner_user_id"' in page.text
    r = c.post("/tasks/new", data={"title": "For mgr",
                                   "owner_user_id": str(mgr.id)},
               follow_redirects=False)
    assert r.status_code == 303
    db = SessionLocal()
    task = db.query(Task).filter_by(title="For mgr").first()
    assert task.owner_user_id == mgr.id
    assert task.owner  # legacy text mirrors staff name
    db.close()


# ---- 2. board GET read-only ----

def test_board_get_does_not_write_for_sales(client):
    sales = _user("s3@example.com", UserRole.SALES)
    _comp, opp = _company_opp(owner_id=sales.id)
    db = SessionLocal()
    o = db.get(Opportunity, opp.id)
    o.updated_at = datetime.utcnow() - timedelta(days=30)
    db.commit(); db.close()
    r = _client(sales).get("/opportunities/board")
    assert r.status_code == 200
    db = SessionLocal()
    assert db.query(Task).count() == 0
    db.close()
    # dashboard as sales also must not write
    _client(sales).get("/dashboard")
    db = SessionLocal()
    assert db.query(Task).count() == 0
    db.close()


# ---- 3. product / asset role guards ----

def test_product_write_manager_only(client):
    sales = _user("s4@example.com", UserRole.SALES)
    mgr = _user("m4@example.com", UserRole.MANAGER)
    cs, cm = _client(sales), _client(mgr)
    assert cs.post("/api/products", json={"name": "X", "sku": "X-1"}).status_code == 403
    assert cs.get("/products/new").status_code == 403
    p = cm.post("/api/products", json={"name": "X", "sku": "X-1"})
    assert p.status_code == 201
    pid = p.json()["id"]
    assert cs.put(f"/api/products/{pid}", json={"name": "Y"}).status_code == 403
    assert cs.delete(f"/api/products/{pid}").status_code == 403
    assert cs.post(f"/product-assets/{pid}/specs", data={}).status_code == 403
    assert cs.post(f"/product-assets/{pid}/assets",
                   files={"file": ("a.pdf", b"%PDF-1.4 x", "application/pdf")},
                   data={"asset_type": "datasheet"}).status_code == 403
    assert cm.delete(f"/api/products/{pid}").status_code == 200


def test_expired_cert_download_needs_confirm(client, uploads_dir):
    sales = _user("s5@example.com", UserRole.SALES)
    db = SessionLocal()
    p = Product(name="P", sku="P-1"); db.add(p); db.flush()
    path = uploads_dir / "product-assets" / str(p.id) / "cert.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"%PDF-1.4 cert")
    from app.models.product_asset import (
        CertificateType, ProductAssetType)
    asset = ProductAsset(
        product_id=p.id, asset_type=ProductAssetType.CERTIFICATE,
        cert_type=CertificateType.CE, title="CE",
        stored_path=f"product-assets/{p.id}/cert.pdf",
        original_filename="cert.pdf", file_size=10,
        mime="application/pdf",
        expiry_date=date.today() - timedelta(days=1), is_current=True)
    db.add(asset); db.commit(); db.refresh(asset); db.close()
    cs = _client(sales)
    assert cs.get(f"/product-assets/assets/{asset.id}/download").status_code == 409
    assert cs.get(
        f"/product-assets/assets/{asset.id}/download?confirm_expired=1"
    ).status_code == 200
    # admin (fixture client) downloads directly
    assert client.get(
        f"/product-assets/assets/{asset.id}/download").status_code == 200


# ---- 4. edit duplicates / product delete refs / pagination ----

def test_edit_duplicate_quote_number_and_sku(client):
    q1 = client.post("/api/quotes", json={"quote_number": "Q-DUP-1"}).json()
    q2 = client.post("/api/quotes", json={"quote_number": "Q-DUP-2"}).json()
    r = client.put(f"/api/quotes/{q2['id']}", json={"quote_number": "Q-DUP-1"})
    assert r.status_code == 400
    r = client.post(f"/quotes/{q2['id']}/edit",
                    data={"quote_number": "Q-DUP-1"})
    assert r.status_code == 400 and "已存在" in r.text
    p1 = client.post("/api/products", json={"name": "A", "sku": "SKU-A"}).json()
    p2 = client.post("/api/products", json={"name": "B", "sku": "SKU-B"}).json()
    assert client.put(f"/api/products/{p2['id']}",
                      json={"sku": "SKU-A"}).status_code == 400
    r = client.post(f"/products/{p2['id']}/edit",
                    data={"name": "B", "sku": "SKU-A"})
    assert r.status_code == 400 and "已存在" in r.text


def test_product_delete_blocked_by_quote_line(client):
    p = client.post("/api/products", json={"name": "A", "sku": "SKU-REF"}).json()
    client.post("/api/quotes", json={
        "quote_number": "Q-REF-1",
        "lines": [{"product_id": p["id"], "quantity": 1, "unit_price": 5}]})
    r = client.delete(f"/api/products/{p['id']}")
    assert r.status_code == 400 and "引用" in r.json()["detail"]
    db = SessionLocal()
    assert db.get(Product, p["id"]) is not None
    db.close()


def test_product_list_pagination(client):
    db = SessionLocal()
    for i in range(30):
        db.add(Product(name=f"Prod {i:02d}", sku=f"PG-{i:02d}"))
    db.commit(); db.close()
    r = client.get("/products")
    assert r.status_code == 200
    assert "Prod 29" not in r.text  # first page only
    r2 = client.get("/products?page=2")
    assert "Prod 29" in r2.text


# ---- 5. validation ----

def test_quote_line_validation(client):
    for lines, disc in [
        ([{"description": "x", "quantity": 0, "unit_price": 5}], None),
        ([{"description": "x", "quantity": 1, "unit_price": -1}], None),
        ([{"description": "x", "quantity": 1, "unit_price": 5}], 99),
    ]:
        payload = {"quote_number": "Q-VAL", "lines": lines}
        if disc is not None:
            payload["discount"] = disc
        assert client.post("/api/quotes", json=payload).status_code == 400
    q = client.post("/api/quotes", json={"quote_number": "Q-VAL-OK"}).json()
    r = client.post(f"/api/quotes/{q['id']}/lines",
                    json={"description": "x", "quantity": 0, "unit_price": 1})
    assert r.status_code == 400


def test_opportunity_and_sample_validation(client):
    comp = client.post("/api/companies", json={"name": "Val Co"}).json()
    assert client.post("/api/opportunities", json={
        "company_id": comp["id"], "title": "x",
        "probability": 101}).status_code == 400
    assert client.post("/api/opportunities", json={
        "company_id": comp["id"], "title": "x",
        "amount": -5}).status_code == 400
    opp = client.post("/api/opportunities", json={
        "company_id": comp["id"], "title": "x"}).json()
    assert client.put(f"/api/opportunities/{opp['id']}",
                      json={"probability": -1}).status_code == 400
    assert client.post("/api/samples", json={
        "opportunity_id": opp["id"], "product_name": "w",
        "shipped_date": "2026-12-10",
        "delivered_date": "2026-12-01"}).status_code == 400
    assert client.post("/api/samples", json={
        "opportunity_id": opp["id"], "product_name": "w",
        "quantity": -1}).status_code == 400
    assert client.post("/api/samples", json={
        "opportunity_id": opp["id"], "product_name": "w",
        "fee": -1}).status_code == 400


# ---- 6. resend + price audit ----

def test_quote_request_resend_entry_and_price_audit(client):
    db = SessionLocal()
    req = QuoteRequest(company_name="Acme", contact_name="Jane",
                       email="jane@acme.example", product_name="Widget",
                       status="approved",
                       email_status="failed: smtp down")
    tier = PriceTier(product_slug="prime-slim-27", product_name="PS27",
                     min_qty=10, unit_price=100, currency="USD",
                     is_active=True)
    db.add_all([req, tier]); db.commit()
    db.refresh(req); db.refresh(tier); db.close()
    page = client.get(f"/quote-requests/{req.id}")
    assert "重发报价邮件" in page.text
    # no sendable account in tests -> still failed, but recorded + audited
    r = client.post(f"/quote-requests/{req.id}/resend-email",
                    follow_redirects=False)
    assert r.status_code == 303
    db = SessionLocal()
    assert db.query(AuditLog).filter_by(action="resend_email").count() == 1
    db.close()
    client.post(f"/settings/price-tables/{tier.id}/delete")
    client.post("/settings/price-tables/import",
                data={"csv_text": "unknown-slug,X,10,5,USD,"})
    db = SessionLocal()
    actions = {a.action for a in db.query(AuditLog).all()}
    assert "price_delete" in actions and "price_import" in actions
    db.close()


# ---- 7. PI / contract guards ----

def test_pi_contract_validation_and_duplicate(client):
    # no buyer / no lines
    q = client.post("/api/quotes", json={"quote_number": "Q-PI-BAD"}).json()
    r = client.post(f"/quotes/{q['id']}/generate-pi", follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]
    db = SessionLocal()
    from app.models import ProformaInvoice
    assert db.query(ProformaInvoice).count() == 0
    db.close()
    # valid quote
    comp, opp = _company_opp(name="Buyer Co")
    q2 = client.post("/api/quotes", json={
        "opportunity_id": opp.id, "quote_number": "Q-PI-OK",
        "lines": [{"description": "W", "quantity": 2, "unit_price": 50}],
    }).json()
    r = client.post(f"/quotes/{q2['id']}/generate-pi", follow_redirects=False)
    assert "/sales-docs/pi/" in r.headers["location"]
    # duplicate without confirm -> bounced with 已有提示
    r = client.post(f"/quotes/{q2['id']}/generate-pi", follow_redirects=False)
    assert "error=" in r.headers["location"]
    r = client.post(f"/quotes/{q2['id']}/generate-pi",
                    data={"confirm_duplicate": "1"}, follow_redirects=False)
    assert "/sales-docs/pi/" in r.headers["location"]
    db = SessionLocal()
    pis = db.query(ProformaInvoice).all()
    assert len(pis) == 2
    assert all(pi.owner_user_id for pi in pis)
    db.close()


# ---- 8. library ----

def test_library_svg_attachment_random_name_folder_roles(client, uploads_dir):
    sales = _user("s6@example.com", UserRole.SALES)
    mgr = _user("m6@example.com", UserRole.MANAGER)
    up = client.post("/api/documents/upload",
                     files={"file": ("logo.svg", b"<svg><script>1</script></svg>",
                                     "image/svg+xml")},
                     data={"category": "documents"})
    assert up.status_code == 201, up.text
    body = up.json()
    assert re.search(r"-\w{8}\.svg$", body["filename"]), body["filename"]
    r = client.get(f"/documents/files/{body['id']}")
    assert r.status_code == 200
    assert "attachment" in r.headers.get("content-disposition", "")
    assert r.headers.get("content-security-policy") == "sandbox"
    cs, cm = _client(sales), _client(mgr)
    assert cs.post("/api/documents/folders",
                   json={"name": "SalesFolder"}).status_code == 403
    folder = cm.post("/api/documents/folders", json={"name": "MgrFolder"})
    assert folder.status_code == 201
    fid = folder.json()["id"]
    assert cs.post(f"/api/documents/folders/{fid}/rename",
                   json={"name": "X"}).status_code == 403
    assert cs.post(f"/api/documents/{body['id']}/move",
                   json={"folder_id": fid}).status_code == 403
    assert cm.post(f"/api/documents/{body['id']}/move",
                   json={"folder_id": fid}).status_code == 200


# ---- 9. duplicate warnings / email / search ----

def test_company_duplicate_warning_and_continue(client):
    client.post("/api/companies", json={
        "name": "Dup Co", "website": "https://dup.example"})
    r = client.post("/api/companies", json={
        "name": "Other", "website": "https://www.dup.example/about"})
    assert r.status_code == 201 and r.json()["warnings"]
    r = client.post("/companies/new", data={"name": "Dup Co"})
    assert r.status_code == 400 and "同名" in r.text
    r = client.post("/companies/new",
                    data={"name": "Dup Co", "confirm_duplicate": "1"},
                    follow_redirects=False)
    assert r.status_code == 303


def test_person_email_validation_duplicate_and_phone_search(client):
    comp = client.post("/api/companies", json={"name": "Mail Co"}).json()
    assert client.post("/api/people", json={
        "company_id": comp["id"], "name": "Bad",
        "email": "not-an-email"}).status_code == 400
    client.post("/api/people", json={
        "company_id": comp["id"], "name": "Jane",
        "email": "jane@mail.example", "phone": "+49 171 5551234"})
    r = client.post("/api/people", json={
        "company_id": comp["id"], "name": "Jane2",
        "email": "JANE@mail.example"})
    assert r.status_code == 201 and r.json()["warnings"]
    r = client.get("/people?q=5551234")
    assert "Jane" in r.text


def test_opportunity_search_by_company(client):
    comp, opp = _company_opp(name="Searchable Industries")
    r = client.get("/opportunities?q=Searchable")
    assert "Deal" in r.text
    r = client.get("/api/opportunities?q=Searchable")
    assert any(o["id"] == opp.id for o in r.json())


# ---- 10. soft delete + delete audit ----

def test_opportunity_soft_delete_and_quote_sample_audit(client):
    comp, opp = _company_opp(name="Soft Co")
    q = client.post("/api/quotes", json={"quote_number": "Q-DEL-1"}).json()
    s = client.post("/api/samples", json={
        "opportunity_id": opp.id, "product_name": "W"}).json()
    assert client.delete(f"/api/quotes/{q['id']}").status_code == 200
    assert client.delete(f"/api/samples/{s['id']}").status_code == 200
    assert client.delete(f"/api/opportunities/{opp.id}").status_code == 200
    assert client.get(f"/api/opportunities/{opp.id}").status_code == 404
    db = SessionLocal()
    row = (db.query(Opportunity)
           .execution_options(skip_soft_delete_filter=True)
           .filter(Opportunity.id == opp.id).first())
    assert row is not None and row.deleted_at is not None
    actions = [(a.action, a.entity) for a in db.query(AuditLog).all()]
    assert ("delete", "opportunity") in actions
    assert ("delete", "quote") in actions
    assert ("delete", "sample") in actions
    db.close()
    assert "Deal" not in client.get("/opportunities").text
