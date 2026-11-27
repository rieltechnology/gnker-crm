"""Password change (self) + admin reset (phase 4 follow-up).

Reuses hash_password / verify_password; the session cookie signs the user
id only, so changing a password never logs the user out.
"""

from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models import User, UserRole
from app.services.passwords import hash_password, verify_password
from app.services.sessions import COOKIE_NAME, make_session_cookie


def _member_client():
    db = SessionLocal()
    member = User(
        email="member@example.com",
        password_hash=hash_password("member-pass"),
        display_name="Member",
        role=UserRole.MEMBER,
        is_active=True,
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    db.close()
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.set(COOKIE_NAME, make_session_cookie(member.id))
    return c, member


def _login(email, password):
    c = TestClient(app, raise_server_exceptions=False)
    return c.post(
        "/login", data={"email": email, "password": password},
        follow_redirects=False,
    )


def test_self_change_wrong_current_rejected(client):
    resp = client.post(
        "/account/password",
        data={"current_password": "wrong-pass",
              "password": "new-password-1", "password2": "new-password-1"},
    )
    assert resp.status_code == 400
    assert "当前密码不对" in resp.text
    db = SessionLocal()
    admin = db.query(User).filter(User.email == "admin@example.com").first()
    assert verify_password("admin-password", admin.password_hash)
    db.close()


def test_self_change_success_and_old_password_dead(client):
    assert client.get("/account/password").status_code == 200
    resp = client.post(
        "/account/password",
        data={"current_password": "admin-password",
              "password": "new-password-1", "password2": "new-password-1"},
    )
    assert resp.status_code == 200
    assert "密码已修改" in resp.text
    # Still logged in with the same cookie.
    assert client.get("/dashboard").status_code == 200
    # New password logs in; old one does not.
    assert _login("admin@example.com", "new-password-1").status_code == 303
    assert _login("admin@example.com", "admin-password").status_code == 401


def test_self_change_validation(client):
    resp = client.post(
        "/account/password",
        data={"current_password": "admin-password",
              "password": "short", "password2": "short"},
    )
    assert resp.status_code == 400
    assert "至少 8 位" in resp.text
    resp = client.post(
        "/account/password",
        data={"current_password": "admin-password",
              "password": "new-password-1", "password2": "different-1"},
    )
    assert resp.status_code == 400
    assert "不一致" in resp.text


def test_member_cannot_open_users_page():
    member_client, _ = _member_client()
    assert member_client.get("/users").status_code == 403


def test_member_cannot_reset_password(client):
    member_client, member = _member_client()
    db = SessionLocal()
    admin = db.query(User).filter(User.email == "admin@example.com").first()
    db.close()
    resp = member_client.post(
        f"/users/{admin.id}/reset-password", data={"password": "hacked-pass-1"}
    )
    assert resp.status_code == 403
    # The admin password is untouched.
    assert _login("admin@example.com", "admin-password").status_code == 303


def test_admin_resets_member_password(client):
    member_client, member = _member_client()
    resp = client.post(
        f"/users/{member.id}/reset-password", data={"password": "reset-pass-99"}
    )
    assert resp.status_code == 200
    assert "已重置" in resp.text
    assert _login("member@example.com", "reset-pass-99").status_code == 303
    assert _login("member@example.com", "member-pass").status_code == 401


def test_admin_cannot_reset_own_password(client):
    db = SessionLocal()
    admin = db.query(User).filter(User.email == "admin@example.com").first()
    db.close()
    resp = client.post(
        f"/users/{admin.id}/reset-password", data={"password": "self-reset-1"}
    )
    assert resp.status_code == 400
    assert "修改密码" in resp.text
    assert _login("admin@example.com", "admin-password").status_code == 303


def test_admin_reset_short_password_rejected(client):
    _, member = _member_client()
    resp = client.post(
        f"/users/{member.id}/reset-password", data={"password": "short"}
    )
    assert resp.status_code == 400
    assert "至少 8 位" in resp.text
