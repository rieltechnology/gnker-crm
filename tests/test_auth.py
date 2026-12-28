"""Login / setup / user-management tests."""

from fastapi.testclient import TestClient

from app.main import app
from app.models import User


def _bare_client():
    return TestClient(app, raise_server_exceptions=False)


def test_setup_creates_first_admin_only_once():
    client = _bare_client()
    resp = client.post(
        "/setup",
        data={
            "email": "boss@example.com",
            "display_name": "Boss",
            "password": "secret-password",
            "password2": "secret-password",
        },
    )
    assert resp.status_code == 200, resp.text  # follows the 303 to /today (batch2 home)
    assert "工作台" in resp.text
    # A second setup attempt is refused: the admin already exists.
    resp2 = client.post(
        "/setup",
        data={
            "email": "other@example.com",
            "display_name": "Other",
            "password": "secret-password",
            "password2": "secret-password",
        },
    )
    assert resp2.status_code == 200  # redirected to /login, which renders
    assert "登录" in resp2.text


def test_setup_rejects_short_password():
    client = _bare_client()
    resp = client.post(
        "/setup",
        data={
            "email": "boss@example.com",
            "display_name": "Boss",
            "password": "short",
            "password2": "short",
        },
    )
    assert resp.status_code == 400
    assert "至少 8 位" in resp.text


def test_unauthenticated_pages_redirect_to_login():
    client = _bare_client()
    for path in ("/dashboard", "/companies", "/mail", "/users"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 303, path
        assert resp.headers["location"].startswith("/login"), path
    resp = client.get("/api/dashboard/summary")
    assert resp.status_code == 401


def test_login_wrong_password_is_rejected(client):
    bad = _bare_client()
    resp = bad.post(
        "/login",
        data={"email": "admin@example.com", "password": "wrong-password"},
    )
    assert resp.status_code == 401
    assert "不对" in resp.text


def test_login_disabled_account_is_rejected(client):
    from app.database import SessionLocal

    db = SessionLocal()
    user = db.query(User).filter(User.email == "admin@example.com").first()
    user.is_active = False
    db.commit()
    db.close()
    bad = _bare_client()
    resp = bad.post(
        "/login",
        data={"email": "admin@example.com", "password": "admin-password"},
    )
    assert resp.status_code == 401


def test_logout_clears_session(client):
    resp = client.get("/logout", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login"
    # The response must clear the session cookie (TestClient's jar keeps
    # its own copy, so check the Set-Cookie header, not the jar).
    set_cookie = resp.headers.get("set-cookie", "")
    assert "gnker_session" in set_cookie
    assert "Max-Age=0" in set_cookie or "expires=" in set_cookie.lower()
    # A client without the cookie is sent back to /login.
    bare = _bare_client()
    resp2 = bare.get("/dashboard", follow_redirects=False)
    assert resp2.status_code == 303
    assert resp2.headers["location"].startswith("/login")


def test_member_cannot_open_user_management(client):
    # Create a member and log in as them.
    resp = client.post(
        "/users/new",
        data={
            "email": "member@example.com",
            "display_name": "Member",
            "password": "member-password",
            "role": "member",
        },
    )
    assert resp.status_code == 200, resp.text  # follows 303 to /users
    member = _bare_client()
    login = member.post(
        "/login",
        data={"email": "member@example.com", "password": "member-password"},
    )
    assert login.status_code == 200
    resp2 = member.get("/users")
    assert resp2.status_code == 403
    # But the member can still use the workbench.
    assert member.get("/dashboard").status_code == 200
