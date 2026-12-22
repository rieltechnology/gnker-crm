"""WhatsApp app secret settings (Meta gate close-out).

The App Secret is pasted by the admin on the WhatsApp accounts page,
stored Fernet-encrypted in app_settings (same pattern as the
WordPress Application Password), shown only as a last-4 mask, and
used for webhook X-Hub-Signature-256 verification with the env
WHATSAPP_APP_SECRET as fallback.
"""

import hashlib
import hmac
import json

import pytest

from app.config import settings
from app.database import SessionLocal
from app.models import User, UserRole
from app.services import app_settings
from app.services.crypto import decrypt_str
from app.services.passwords import hash_password
from app.services.sessions import COOKIE_NAME, make_session_cookie
from app.services.whatsapp_sync import (
    APP_SECRET_SETTING_KEY,
    DEFAULT_WHATSAPP_APP_ID,
    get_app_id,
    resolve_app_secret,
)

DB_SECRET = "db-app-secret-0123456789abcdef"
ENV_SECRET = "env-app-secret-fedcba9876543210"


@pytest.fixture(autouse=True)
def _no_env_secret(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", "")
    monkeypatch.setattr(settings, "whatsapp_verify_token", "test-verify-token")
    yield


def _save(client, app_id="", app_secret="", clear=""):
    return client.post(
        "/whatsapp/accounts/app-config",
        data={
            "app_id": app_id,
            "app_secret": app_secret,
            "clear_app_secret": clear,
        },
        follow_redirects=False,
    )


def _post_webhook(client, secret):
    raw = json.dumps(
        {"object": "whatsapp_business_account", "entry": []}
    ).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post(
        "/api/whatsapp/webhook",
        content=raw,
        headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )


def test_admin_saves_secret_masked_and_encrypted(client):
    page = client.get("/whatsapp/accounts")
    assert page.status_code == 200
    assert "应用密钥（Webhook 验签）" in page.text
    assert DEFAULT_WHATSAPP_APP_ID in page.text  # prefilled app id
    assert "未设置" in page.text

    resp = _save(client, app_id=DEFAULT_WHATSAPP_APP_ID, app_secret=DB_SECRET)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/whatsapp/accounts?saved=1"

    db = SessionLocal()
    stored = app_settings.get_setting(db, APP_SECRET_SETTING_KEY)
    assert stored and stored != DB_SECRET  # encrypted at rest
    assert decrypt_str(stored) == DB_SECRET
    assert get_app_id(db) == DEFAULT_WHATSAPP_APP_ID
    assert resolve_app_secret(db) == DB_SECRET
    db.close()

    page = client.get("/whatsapp/accounts?saved=1")
    assert "应用密钥设置已保存" in page.text
    assert f"已设置（尾号 {DB_SECRET[-4:]}）" in page.text
    assert DB_SECRET not in page.text  # plaintext never rendered


def test_empty_submit_keeps_and_clear_removes(client):
    _save(client, app_id="111222333", app_secret=DB_SECRET)

    resp = _save(client, app_id="111222333", app_secret="")
    assert resp.status_code == 303
    db = SessionLocal()
    assert resolve_app_secret(db) == DB_SECRET
    assert get_app_id(db) == "111222333"
    db.close()

    resp = _save(client, app_id="111222333", app_secret="", clear="1")
    assert resp.status_code == 303
    db = SessionLocal()
    assert resolve_app_secret(db) == ""  # no env fallback configured
    db.close()
    page = client.get("/whatsapp/accounts")
    assert "未设置" in page.text


def test_non_admin_blocked_and_section_hidden(client):
    db = SessionLocal()
    member = User(
        email="member@example.com",
        password_hash=hash_password("member-password"),
        display_name="小王",
        role=UserRole.MEMBER,
        is_active=True,
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    member_id = member.id
    db.close()

    client.cookies.set(COOKIE_NAME, make_session_cookie(member_id))
    resp = _save(client, app_id="1", app_secret=DB_SECRET)
    assert resp.status_code == 403

    page = client.get("/whatsapp/accounts")
    assert page.status_code == 200
    assert "应用密钥（Webhook 验签）" not in page.text

    db = SessionLocal()
    assert resolve_app_secret(db) == ""
    db.close()


def test_webhook_signature_with_db_secret(client):
    _save(client, app_id=DEFAULT_WHATSAPP_APP_ID, app_secret=DB_SECRET)
    assert _post_webhook(client, DB_SECRET).status_code == 200
    assert _post_webhook(client, "wrong-secret").status_code == 403


def test_webhook_env_fallback(client, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", ENV_SECRET)
    assert _post_webhook(client, ENV_SECRET).status_code == 200
    assert _post_webhook(client, "wrong-secret").status_code == 403


def test_db_secret_wins_over_env(client, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", ENV_SECRET)
    _save(client, app_id=DEFAULT_WHATSAPP_APP_ID, app_secret=DB_SECRET)
    assert _post_webhook(client, DB_SECRET).status_code == 200
    assert _post_webhook(client, ENV_SECRET).status_code == 403


def test_webhook_rejects_when_no_secret_anywhere(client):
    assert _post_webhook(client, DB_SECRET).status_code == 403
