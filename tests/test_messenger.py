"""Messenger channel: webhook verify/signature/dedupe/echo/receipts,
24h window send block, send mock, console render, settings masking.

Graph API calls are monkeypatched at the messenger_api module —
no real Meta calls in tests.
"""

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.database import SessionLocal
from app.models import (
    MessengerAccount,
    MessengerConversation,
    MessengerMessage,
    MessengerWebhookEvent,
)
from app.services import messenger_api, messenger_sync

TEST_SECRET = "test-app-secret"
PAGE_ID = "795310507175090"
PSID = "1234567890123456"


@pytest.fixture()
def _messenger_settings(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", TEST_SECRET)


def _make_account(token="page-token-abcdef1234", page_id=PAGE_ID):
    db = SessionLocal()
    account = MessengerAccount(page_id=page_id, page_name="Gnker")
    db.add(account)
    db.flush()
    messenger_sync.save_credentials(db, account, {"access_token": token})
    db.commit()
    db.refresh(account)
    account_id = account.id
    db.close()
    return account_id


def _payload(events, page_id=PAGE_ID):
    return {
        "object": "page",
        "entry": [{"id": page_id, "time": 1766400000, "messaging": events}],
    }


def _message_event(mid="mid.1", text="Hi, MOQ for K400?", ts_ms=None, echo=False):
    if ts_ms is None:
        ts_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    sender = PAGE_ID if echo else PSID
    recipient = PSID if echo else PAGE_ID
    message = {"mid": mid, "text": text}
    if echo:
        message["is_echo"] = True
    return {
        "sender": {"id": sender},
        "recipient": {"id": recipient},
        "timestamp": ts_ms,
        "message": message,
    }


def _post_webhook(client, payload, secret=TEST_SECRET):
    raw = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post(
        "/api/messenger/webhook",
        content=raw,
        headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )


# ---- Webhook verify (GET) ----

def test_webhook_verify_ok_and_bad_token(client):
    db = SessionLocal()
    token = messenger_sync.ensure_verify_token(db)
    db.close()
    ok = client.get(
        "/api/messenger/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": token,
            "hub.challenge": "challenge-123",
        },
    )
    assert ok.status_code == 200
    assert ok.text == "challenge-123"
    bad = client.get(
        "/api/messenger/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong",
            "hub.challenge": "challenge-123",
        },
    )
    assert bad.status_code == 403


def test_webhook_verify_no_token_stored_rejected(client):
    resp = client.get(
        "/api/messenger/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "anything",
            "hub.challenge": "x",
        },
    )
    assert resp.status_code == 403


# ---- Webhook POST: signature + intake ----

def test_webhook_bad_signature_rejected(client, _messenger_settings):
    _make_account()
    resp = _post_webhook(client, _payload([_message_event()]), secret="nope")
    assert resp.status_code == 403
    db = SessionLocal()
    assert db.query(MessengerMessage).count() == 0
    db.close()


def test_webhook_no_app_secret_rejected(client, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", "")
    _make_account()
    resp = _post_webhook(client, _payload([_message_event()]))
    assert resp.status_code == 403


def test_webhook_inbound_creates_pending_conversation(
    client, _messenger_settings
):
    account_id = _make_account()
    resp = _post_webhook(client, _payload([_message_event()]))
    assert resp.status_code == 200
    db = SessionLocal()
    msg = db.query(MessengerMessage).one()
    assert msg.direction == "incoming"
    assert msg.body_text == "Hi, MOQ for K400?"
    assert msg.is_echo is False
    conv = db.query(MessengerConversation).one()
    assert conv.account_id == account_id
    assert conv.psid == PSID
    assert conv.status == "pending"
    assert conv.unread_count == 1
    assert conv.last_inbound_at is not None
    event = db.query(MessengerWebhookEvent).one()
    assert event.processed is True
    assert event.event_type == "message"
    db.close()


def test_webhook_dedupe_by_mid(client, _messenger_settings):
    _make_account()
    payload = _payload([_message_event()])
    assert _post_webhook(client, payload).status_code == 200
    assert _post_webhook(client, payload).status_code == 200
    db = SessionLocal()
    assert db.query(MessengerMessage).count() == 1
    # Redelivery must not double-count unread.
    assert db.query(MessengerConversation).one().unread_count == 1
    db.close()


def test_webhook_echo_is_page_sent_not_customer(client, _messenger_settings):
    _make_account()
    # Customer writes first (pending, unread 1)…
    _post_webhook(client, _payload([_message_event(mid="mid.in")]))
    # …then the Page replies from the Facebook app (echo).
    resp = _post_webhook(
        client,
        _payload([_message_event(mid="mid.echo", text="MOQ is 10 pcs", echo=True)]),
    )
    assert resp.status_code == 200
    db = SessionLocal()
    echo = (
        db.query(MessengerMessage)
        .filter(MessengerMessage.mid == "mid.echo")
        .one()
    )
    assert echo.direction == "outgoing"
    assert echo.is_echo is True
    assert echo.psid == PSID
    conv = db.query(MessengerConversation).one()
    # Echo moves pending -> following, does not add unread, and
    # does not touch the inbound/window clock.
    assert conv.status == "following"
    assert conv.unread_count == 1
    assert conv.last_outbound_at is not None
    db.close()


def test_webhook_unknown_page_logged_not_processed(
    client, _messenger_settings
):
    _make_account()
    resp = _post_webhook(
        client, _payload([_message_event()], page_id="999999999")
    )
    assert resp.status_code == 200
    db = SessionLocal()
    assert db.query(MessengerMessage).count() == 0
    event = db.query(MessengerWebhookEvent).one()
    assert event.processed is False
    assert event.error == "unknown page"
    db.close()


def test_webhook_delivery_and_read_receipts(client, _messenger_settings):
    account_id = _make_account()
    _post_webhook(client, _payload([_message_event(mid="mid.in")]))
    db = SessionLocal()
    conv = db.query(MessengerConversation).one()
    sent_at = datetime.utcnow()
    out = MessengerMessage(
        account_id=account_id,
        conversation_id=conv.id,
        mid="mid.out",
        direction="outgoing",
        psid=PSID,
        body_text="reply",
        status="sent",
        sent_at=sent_at,
    )
    db.add(out)
    db.commit()
    db.close()

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    delivery = {
        "sender": {"id": PSID},
        "recipient": {"id": PAGE_ID},
        "timestamp": now_ms,
        "delivery": {"mids": ["mid.out"], "watermark": now_ms},
    }
    assert _post_webhook(client, _payload([delivery])).status_code == 200
    db = SessionLocal()
    out = db.query(MessengerMessage).filter_by(mid="mid.out").one()
    assert out.status == "delivered"
    assert out.delivered_at is not None
    db.close()

    read = {
        "sender": {"id": PSID},
        "recipient": {"id": PAGE_ID},
        "timestamp": now_ms,
        "read": {"watermark": now_ms},
    }
    assert _post_webhook(client, _payload([read])).status_code == 200
    db = SessionLocal()
    out = db.query(MessengerMessage).filter_by(mid="mid.out").one()
    assert out.status == "read"
    assert out.read_at is not None
    db.close()

    # A stale delivery receipt must not move read backwards.
    assert _post_webhook(client, _payload([delivery])).status_code == 200
    db = SessionLocal()
    out = db.query(MessengerMessage).filter_by(mid="mid.out").one()
    assert out.status == "read"
    db.close()


def test_webhook_attachment_only_message(client, _messenger_settings):
    _make_account()
    event = _message_event(mid="mid.img", text="")
    event["message"] = {
        "mid": "mid.img",
        "attachments": [
            {"type": "image", "payload": {"url": "https://example.com/a.jpg"}}
        ],
    }
    assert _post_webhook(client, _payload([event])).status_code == 200
    db = SessionLocal()
    msg = db.query(MessengerMessage).one()
    assert msg.body_text == "[图片]"
    assert "example.com" in msg.attachments_json
    db.close()


# ---- Sending ----

def test_send_in_window_mock(client, _messenger_settings, monkeypatch):
    account_id = _make_account()
    _post_webhook(client, _payload([_message_event()]))
    calls = {}

    def fake_send(token, psid, body):
        calls.update(token=token, psid=psid, body=body)
        return "mid.sent1"

    monkeypatch.setattr(messenger_api, "send_text", fake_send)
    resp = client.post(
        f"/messenger/{account_id}/{PSID}/send",
        data={"body": "Hi, MOQ is 10 pcs."},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert calls == {
        "token": "page-token-abcdef1234",
        "psid": PSID,
        "body": "Hi, MOQ is 10 pcs.",
    }
    db = SessionLocal()
    out = db.query(MessengerMessage).filter_by(mid="mid.sent1").one()
    assert out.direction == "outgoing"
    assert out.status == "sent"
    # Pending -> following after our reply.
    assert db.query(MessengerConversation).one().status == "following"
    db.close()


def test_send_outside_window_blocked(client, _messenger_settings, monkeypatch):
    account_id = _make_account()
    old_ms = int(
        (datetime.now(timezone.utc) - timedelta(hours=25)).timestamp() * 1000
    )
    _post_webhook(client, _payload([_message_event(ts_ms=old_ms)]))

    def fake_send(token, psid, body):  # must never be called
        raise AssertionError("Meta must not be called outside the window")

    monkeypatch.setattr(messenger_api, "send_text", fake_send)
    resp = client.post(
        f"/messenger/{account_id}/{PSID}/send",
        data={"body": "hello?"},
    )
    assert resp.status_code == 400
    assert "24 小时回复窗口已关闭" in resp.text
    db = SessionLocal()
    assert (
        db.query(MessengerMessage)
        .filter(MessengerMessage.direction == "outgoing")
        .count()
        == 0
    )
    db.close()


def test_send_without_any_inbound_blocked(client, monkeypatch):
    account_id = _make_account()
    monkeypatch.setattr(
        messenger_api,
        "send_text",
        lambda *a: (_ for _ in ()).throw(AssertionError("no Meta call")),
    )
    resp = client.post(
        f"/messenger/{account_id}/{PSID}/send", data={"body": "hi"}
    )
    assert resp.status_code == 400
    assert "窗口已关闭" in resp.text


# ---- Console + settings UI ----

def test_console_renders_list_chat_profile(client, _messenger_settings):
    account_id = _make_account()
    _post_webhook(client, _payload([_message_event()]))
    resp = client.get("/messenger")
    assert resp.status_code == 200
    assert "待回复 (1)" in resp.text
    assert "Hi, MOQ for K400?" in resp.text
    detail = client.get(f"/messenger/{account_id}/{PSID}")
    assert detail.status_code == 200
    assert "会话管理" in detail.text
    assert "AI 起草回复" in detail.text
    # Opening cleared the unread counter.
    db = SessionLocal()
    assert db.query(MessengerConversation).one().unread_count == 0
    db.close()


def test_console_empty_state_without_account(client):
    resp = client.get("/messenger")
    assert resp.status_code == 200
    assert "还没有接入 Facebook 主页" in resp.text


def test_accounts_page_masks_token_and_shows_verify_token(client):
    _make_account(token="page-token-abcdef1234")
    resp = client.get("/messenger/accounts")
    assert resp.status_code == 200
    # Full token never rendered; only the last 4.
    assert "page-token-abcdef1234" not in resp.text
    assert "尾号 1234" in resp.text
    assert "/api/messenger/webhook" in resp.text
    db = SessionLocal()
    token = messenger_sync.get_verify_token(db)
    db.close()
    assert token and token in resp.text


def test_add_account_stores_token_encrypted(client):
    resp = client.post(
        "/messenger/accounts",
        data={
            "page_id": PAGE_ID,
            "page_name": "Gnker",
            "access_token_value": "page-token-abcdef1234",
        },
    )
    assert resp.status_code == 200
    db = SessionLocal()
    account = db.query(MessengerAccount).one()
    assert "page-token-abcdef1234" not in account.credentials_encrypted
    assert messenger_sync.access_token(account) == "page-token-abcdef1234"
    db.close()
    # Duplicate page rejected.
    dup = client.post(
        "/messenger/accounts",
        data={
            "page_id": PAGE_ID,
            "page_name": "Gnker",
            "access_token_value": "other-token",
        },
    )
    assert dup.status_code == 400


def test_connection_test_mock(client, monkeypatch):
    account_id = _make_account()
    monkeypatch.setattr(
        messenger_api,
        "get_page_info",
        lambda page_id, token: {"id": page_id, "name": "Gnker Official"},
    )
    resp = client.post(f"/messenger/accounts/{account_id}/test")
    assert resp.status_code == 200
    assert "连接正常" in resp.text
    db = SessionLocal()
    account = db.query(MessengerAccount).one()
    assert account.page_name == "Gnker Official"
    assert account.last_sync_at is not None
    db.close()


def test_management_status_assign_note(client, _messenger_settings):
    account_id = _make_account()
    _post_webhook(client, _payload([_message_event()]))
    resp = client.post(
        f"/messenger/{account_id}/{PSID}/status",
        data={"status": "done"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    bad = client.post(
        f"/messenger/{account_id}/{PSID}/status", data={"status": "bogus"}
    )
    assert bad.status_code == 400
    client.post(
        f"/messenger/{account_id}/{PSID}/note",
        data={"internal_note": "等客户确认数量"},
    )
    db = SessionLocal()
    conv = db.query(MessengerConversation).one()
    assert conv.status == "done"
    assert conv.internal_note == "等客户确认数量"
    db.close()
    # A new customer message reopens a done conversation.
    _post_webhook(client, _payload([_message_event(mid="mid.2")]))
    db = SessionLocal()
    assert db.query(MessengerConversation).one().status == "pending"
    db.close()


def test_sidebar_has_messenger_entry(client):
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert 'href="/messenger"' in resp.text
    assert "Messenger" in resp.text
