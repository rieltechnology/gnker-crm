"""Roles / ownership / audit / auto-assign （客户带不走） + console height."""

from pathlib import Path

from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models import AuditLog, Company, User, UserRole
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


def _seed_companies(owner_a, owner_b):
    db = SessionLocal()
    db.add_all([
        Company(name="Mine Co", owner_user_id=owner_a),
        Company(name="Theirs Co", owner_user_id=owner_b),
        Company(name="Pool Co", owner_user_id=None),
    ])
    db.commit(); db.close()


def test_sales_isolation_list_detail_search(client):
    a = _user("a@example.com", UserRole.SALES)
    b = _user("b@example.com", UserRole.SALES)
    _seed_companies(a.id, b.id)
    c = _client(a)
    r = c.get("/companies")
    assert "Mine Co" in r.text and "Pool Co" in r.text
    assert "Theirs Co" not in r.text
    db = SessionLocal()
    theirs = db.query(Company).filter_by(name="Theirs Co").first()
    mine = db.query(Company).filter_by(name="Mine Co").first()
    db.close()
    r = c.get(f"/companies/{theirs.id}", follow_redirects=False)
    assert r.status_code == 303  # bounced, not shown
    r = c.get(f"/companies/{mine.id}")
    assert r.status_code == 200 and "Mine Co" in r.text
    r = c.get("/search?q=Theirs")
    assert "Theirs Co" not in r.text
    # audit: sales viewing own customer logged
    db = SessionLocal()
    assert db.query(AuditLog).filter_by(action="view", actor_user_id=a.id).count() >= 1
    db.close()


def test_manager_sees_all_sales_lockdown(client):
    mgr = _user("mgr@example.com", UserRole.MANAGER)
    a = _user("a2@example.com", UserRole.SALES)
    b = _user("b2@example.com", UserRole.SALES)
    _seed_companies(a.id, b.id)
    r = _client(mgr).get("/companies")
    assert "Mine Co" in r.text and "Theirs Co" in r.text
    c = _client(a)
    assert c.get("/companies/export.xlsx").status_code == 403
    assert c.get("/settings/price-tables").status_code == 403
    assert c.get("/users").status_code == 403
    assert c.get("/settings/audit-log").status_code == 403
    db = SessionLocal()
    mine = db.query(Company).filter_by(name="Mine Co").first()
    db.close()
    assert c.post(f"/companies/{mine.id}/delete").status_code == 403
    # manager also locked out of price tables / export
    cm = _client(mgr)
    assert cm.get("/settings/price-tables").status_code == 403
    assert cm.get("/companies/export.xlsx").status_code == 403


def test_claim_reassign_transfer(client):
    a = _user("a3@example.com", UserRole.SALES)
    b = _user("b3@example.com", UserRole.SALES)
    mgr = _user("mgr3@example.com", UserRole.MANAGER)
    _seed_companies(a.id, b.id)
    db = SessionLocal()
    pool = db.query(Company).filter_by(name="Pool Co").first()
    mine = db.query(Company).filter_by(name="Mine Co").first()
    pool_id, mine_id = pool.id, mine.id
    db.close()
    c = _client(a)
    assert c.post(f"/ownership/company/{pool_id}/claim",
                  data={"next": "/companies"}).status_code == 200
    # already owned -> invisible to the other sales (404, not leaked)
    assert _client(b).post(f"/ownership/company/{pool_id}/claim",
                           data={}).status_code in (404, 409)
    # sales cannot reassign; manager can
    assert c.post(f"/ownership/company/{mine_id}/reassign",
                  data={"user_id": b.id}).status_code == 403
    assert _client(mgr).post(f"/ownership/company/{mine_id}/reassign",
                             data={"user_id": b.id}).status_code == 200
    # admin disables b with transfer to a: b's records move, login blocked
    r = client.post(f"/users/{b.id}/toggle", data={"transfer_to": str(a.id)})
    assert r.status_code == 200
    db = SessionLocal()
    assert db.get(Company, mine_id).owner_user_id == a.id
    assert db.get(User, b.id).is_active is False
    actions = {x.action for x in db.query(AuditLog).all()}
    db.close()
    assert {"claim", "reassign", "disable_user"} <= actions
    assert _client(b).get("/companies", follow_redirects=False).status_code == 303


def test_auto_assign_round_robin_and_country(client):
    from app.services.app_settings import set_setting
    from app.services.permissions import pick_assignee

    a = _user("a4@example.com", UserRole.SALES)
    b = _user("b4@example.com", UserRole.SALES)
    db = SessionLocal()
    picks = [pick_assignee(db), pick_assignee(db), pick_assignee(db)]
    assert picks == [a.id, b.id, a.id]
    set_setting(db, "assignment_mode", "by_country")
    set_setting(db, "assignment_country_map", '{"Germany": %d}' % b.id)
    db.commit()
    assert pick_assignee(db, "Germany") == b.id
    set_setting(db, "assignment_mode", "off")
    db.commit()
    assert pick_assignee(db) is None
    db.close()


def test_readonly_no_writes_and_public_quote_models(client):
    ro = _user("ro@example.com", UserRole.READONLY)
    c = _client(ro)
    assert c.get("/companies").status_code == 200
    assert c.post("/companies/new", data={"name": "X"}).status_code == 403
    anon = TestClient(app, raise_server_exceptions=False)
    r = anon.get("/api/quote-models")
    assert r.status_code == 200
    assert "unit_price" not in r.text


def test_login_audit_and_role_change(client):
    a = _user("a5@example.com", UserRole.SALES)
    anon = TestClient(app, raise_server_exceptions=False)
    r = anon.post("/login", data={"email": "a5@example.com",
                                  "password": "password-123"})
    assert r.status_code == 200
    assert client.post(f"/users/{a.id}/role",
                       data={"role": "manager"}).status_code == 200
    db = SessionLocal()
    assert db.get(User, a.id).effective_role == "manager"
    actions = {x.action for x in db.query(AuditLog).all()}
    db.close()
    assert {"login", "role_change"} <= actions
    assert client.get("/settings/audit-log").status_code == 200


def test_console_height_css_guards():
    css = Path("app/static/css/style.css").read_text()
    assert "height: calc(100dvh - 92px)" in css
    assert ".console-rows { flex: 1 1 auto; min-height: 220px" in css
    assert ".console-thread { flex: 1 1 auto; min-height: 220px" in css
    assert ".console-tabs { flex-wrap: nowrap" in css
