"""WhatsApp Cloud API tests (plan §7).

Webhook security + intake + send rules + display name / templates +
migration round-trip. Graph API calls are monkeypatched at the
whatsapp_api function level — no real Meta traffic.
"""

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.config import settings
from app.database import SessionLocal
from app.models import (
    Company,
    MessageDirection,
    Person,
    WhatsappAccount,
    WhatsappMessage,
    WhatsappTemplate,
    WhatsappWebhookEvent,
)
from app.services import whatsapp_api
from app.services.whatsapp_sync import parse_e164
from app.services.crypto import encrypt_str

TEST_SECRET = "test-app-secret"
TEST_VERIFY_TOKEN = "test-verify-token"
PNID = "123456789012345"
WABA = "987654321098765"


@pytest.fixture(autouse=True)
def _whatsapp_settings(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", TEST_SECRET)
    monkeypatch.setattr(settings, "whatsapp_verify_token", TEST_VERIFY_TOKEN)
    monkeypatch.setattr(settings, "whatsapp_api_version", "v27.0")
    yield


def _make_account(db, phone_number="8618046650018", phone_number_id=PNID, name="GNKER 销售"):
    account = WhatsappAccount(
        name=name,
        phone_number=phone_number,
        phone_number_id=phone_number_id,
        waba_id=WABA,
        display_name="GNKER",
        name_status="APPROVED",
        status="CONNECTED",
    )
    db.add(account)
    db.flush()
    account.credentials_encrypted = encrypt_str(
        json.dumps({"access_token": "test-system-user-token"})
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return account


def _signed_payload(payload: dict) -> tuple[bytes, str]:
    raw = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(
        TEST_SECRET.encode(), raw, hashlib.sha256
    ).hexdigest()
    return raw, sig


def _inbound_payload(pnid=PNID, wa_id="8613800000000", wamid="wamid.001",
                     body="你好，我想咨询 K400", name="张三", ts=None):
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": WABA,
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "8618046650018",
                                "phone_number_id": pnid,
                            },
                            "contacts": [
                                {"profile": {"name": name}, "wa_id": wa_id}
                            ],
                            "messages": [
                                {
                                    "from": wa_id,
                                    "id": wamid,
                                    "timestamp": str(int(ts or 1764370000)),
                                    "type": "text",
                                    "text": {"body": body},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def _post_webhook(client, payload: dict, secret: str = TEST_SECRET):
    raw = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post(
        "/api/whatsapp/webhook",
        content=raw,
        headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )


# ---- Handshake ----

def test_webhook_handshake_ok(client):
    resp = client.get(
        "/api/whatsapp/webhook?hub.mode=subscribe"
        f"&hub.verify_token={TEST_VERIFY_TOKEN}&hub.challenge=abc123"
    )
    assert resp.status_code == 200
    assert resp.text == "abc123"
    assert "application/json" not in resp.headers.get("content-type", "")


def test_webhook_handshake_wrong_token(client):
    resp = client.get(
        "/api/whatsapp/webhook?hub.mode=subscribe"
        "&hub.verify_token=wrong&hub.challenge=abc123"
    )
    assert resp.status_code == 403


def test_webhook_handshake_wrong_mode(client):
    resp = client.get(
        "/api/whatsapp/webhook?hub.mode=unsubscribe"
        f"&hub.verify_token={TEST_VERIFY_TOKEN}&hub.challenge=abc123"
    )
    assert resp.status_code == 403


def test_webhook_get_no_params_is_403(client):
    assert client.get("/api/whatsapp/webhook").status_code == 403


# ---- Signature ----

def test_webhook_post_valid_signature_stores_message(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    resp = _post_webhook(client, _inbound_payload())
    assert resp.status_code == 200
    db = SessionLocal()
    msgs = db.query(WhatsappMessage).all()
    assert len(msgs) == 1
    assert msgs[0].provider_id == "wamid.001"
    assert msgs[0].body_text == "你好，我想咨询 K400"
    assert msgs[0].wa_id == "8613800000000"
    assert msgs[0].customer_name == "张三"
    assert msgs[0].direction == MessageDirection.INCOMING
    assert msgs[0].is_read is False
    assert db.query(WhatsappWebhookEvent).count() == 1
    db.close()


def test_webhook_post_bad_signature_rejected(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    resp = _post_webhook(client, _inbound_payload(), secret="wrong-secret")
    assert resp.status_code == 403
    db = SessionLocal()
    assert db.query(WhatsappMessage).count() == 0
    assert db.query(WhatsappWebhookEvent).count() == 0
    db.close()


def test_webhook_post_missing_signature_rejected(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    raw = json.dumps(_inbound_payload()).encode("utf-8")
    resp = client.post(
        "/api/whatsapp/webhook",
        content=raw,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 403
    db = SessionLocal()
    assert db.query(WhatsappMessage).count() == 0
    db.close()


def test_webhook_post_no_app_secret_rejected(client, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", "")
    db = SessionLocal()
    _make_account(db)
    db.close()
    resp = _post_webhook(client, _inbound_payload())
    assert resp.status_code == 403
    db = SessionLocal()
    assert db.query(WhatsappMessage).count() == 0
    db.close()


def test_webhook_signature_uses_raw_body(client):
    """The same JSON with different whitespace must still verify —
    the signature is computed over the raw bytes as sent, not over a
    re-serialized body."""
    db = SessionLocal()
    _make_account(db)
    db.close()
    payload = _inbound_payload()
    raw = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    sig = "sha256=" + hmac.new(TEST_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    resp = client.post(
        "/api/whatsapp/webhook",
        content=raw,
        headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )
    assert resp.status_code == 200
    db = SessionLocal()
    assert db.query(WhatsappMessage).count() == 1
    db.close()


# ---- Intake ----

def test_duplicate_wamid_stored_once(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    assert _post_webhook(client, _inbound_payload()).status_code == 200
    assert _post_webhook(client, _inbound_payload()).status_code == 200
    db = SessionLocal()
    assert db.query(WhatsappMessage).count() == 1
    db.close()


def test_status_receipts_advance_and_stale_ignored(client):
    db = SessionLocal()
    account = _make_account(db)
    row = WhatsappMessage(
        account_id=account.id,
        provider_id="wamid.out1",
        direction=MessageDirection.OUTGOING,
        wa_id="8613800000000",
        body_text="你好",
        msg_type="text",
        status="sent",
        received_at=datetime.utcnow(),
    )
    db.add(row)
    db.commit()
    db.close()

    def _statuses(status_list):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": WABA,
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {"phone_number_id": PNID},
                                "statuses": [
                                    {
                                        "id": "wamid.out1",
                                        "status": s,
                                        "timestamp": "1764370100",
                                        "recipient_id": "8613800000000",
                                    }
                                    for s in status_list
                                ],
                            },
                        }
                    ],
                }
            ],
        }
        return _post_webhook(client, payload)

    assert _statuses(["delivered"]).status_code == 200
    db = SessionLocal()
    assert db.query(WhatsappMessage).first().status == "delivered"
    db.close()
    assert _statuses(["read"]).status_code == 200
    db = SessionLocal()
    assert db.query(WhatsappMessage).first().status == "read"
    db.close()
    # Out-of-order older receipt must not move it back.
    assert _statuses(["delivered"]).status_code == 200
    db = SessionLocal()
    assert db.query(WhatsappMessage).first().status == "read"
    db.close()


def test_status_failed_writes_error(client):
    db = SessionLocal()
    account = _make_account(db)
    db.add(
        WhatsappMessage(
            account_id=account.id,
            provider_id="wamid.out2",
            direction=MessageDirection.OUTGOING,
            wa_id="8613800000000",
            body_text="你好",
            msg_type="text",
            status="sent",
            received_at=datetime.utcnow(),
        )
    )
    db.commit()
    db.close()
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": WABA,
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": PNID},
                            "statuses": [
                                {
                                    "id": "wamid.out2",
                                    "status": "failed",
                                    "timestamp": "1764370100",
                                    "recipient_id": "8613800000000",
                                    "errors": [
                                        {"code": 131047, "title": "对方号码已注销"}
                                    ],
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    assert _post_webhook(client, payload).status_code == 200
    db = SessionLocal()
    row = db.query(WhatsappMessage).first()
    assert row.status == "failed"
    assert "对方号码已注销" in row.status_error
    db.close()


def test_multi_account_routing(client):
    db = SessionLocal()
    _make_account(db, phone_number="8618046650018", phone_number_id=PNID)
    _make_account(
        db, phone_number="8618800000000", phone_number_id="222222222222222",
        name="GNKER 备用",
    )
    db.close()
    assert _post_webhook(client, _inbound_payload()).status_code == 200
    payload2 = _inbound_payload(
        pnid="222222222222222", wamid="wamid.002", body="第二号的消息"
    )
    assert _post_webhook(client, payload2).status_code == 200
    db = SessionLocal()
    rows = db.query(WhatsappMessage).order_by(WhatsappMessage.id).all()
    assert len(rows) == 2
    assert rows[0].account_id != rows[1].account_id
    assert rows[1].body_text == "第二号的消息"
    db.close()


def test_unknown_message_type_and_missing_fields_do_not_error(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    payload = _inbound_payload(wamid="wamid.unk", body="")
    payload["entry"][0]["changes"][0]["value"]["messages"][0]["type"] = "sticker"
    payload["entry"][0]["changes"][0]["value"]["messages"][0]["sticker"] = {
        "id": "media-1",
        "mime_type": "image/webp",
    }
    assert _post_webhook(client, payload).status_code == 200
    db = SessionLocal()
    row = db.query(WhatsappMessage).first()
    assert row.msg_type == "sticker"
    assert row.media_id == "media-1"
    db.close()
    # A payload with no messages key at all must not raise.
    assert _post_webhook(client, {"object": "whatsapp_business_account", "entry": []}).status_code == 200
    assert _post_webhook(client, {"object": "something_else"}).status_code == 200


def test_phone_matching_links_person(client):
    db = SessionLocal()
    account = _make_account(db)
    company = Company(name="测试公司")
    db.add(company)
    db.flush()
    person = Person(
        company_id=company.id, name="张三", phone="+86 13800000000"
    )
    db.add(person)
    db.commit()
    person_id = person.id
    company_id = company.id
    db.close()
    assert _post_webhook(client, _inbound_payload()).status_code == 200
    db = SessionLocal()
    row = db.query(WhatsappMessage).first()
    assert row.person_id == person_id
    assert row.company_id == company_id
    db.close()


def test_phone_matching_without_country_code(client):
    db = SessionLocal()
    _make_account(db)
    company = Company(name="测试公司")
    db.add(company)
    db.flush()
    person = Person(company_id=company.id, name="李四", phone="13800000000")
    db.add(person)
    db.commit()
    person_id = person.id
    db.close()
    assert _post_webhook(client, _inbound_payload()).status_code == 200
    db = SessionLocal()
    row = db.query(WhatsappMessage).first()
    assert row.person_id == person_id
    db.close()


def test_unmatched_shows_unlinked(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    assert _post_webhook(client, _inbound_payload()).status_code == 200
    resp = client.get("/whatsapp")
    assert resp.status_code == 200
    assert "未关联" in resp.text
    assert "张三" in resp.text


def test_opening_conversation_marks_read_and_badge(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    _post_webhook(client, _inbound_payload())
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    # The WhatsApp badge itself (not just any nav-badge): the unread
    # incoming message must count toward the sidebar total.
    assert '<span>WhatsApp</span> <span class="nav-badge">1</span>' in resp.text
    resp = client.get("/whatsapp/1/8613800000000")
    assert resp.status_code == 200
    db = SessionLocal()
    assert db.query(WhatsappMessage).first().is_read is True
    db.close()
    # After opening, the badge is gone.
    resp = client.get("/dashboard")
    assert '<span>WhatsApp</span> <span class="nav-badge">' not in resp.text


# ---- Sending ----

def _seed_inbound(client, minutes_ago=60):
    db = SessionLocal()
    account = _make_account(db)
    db.add(
        WhatsappMessage(
            account_id=account.id,
            provider_id="wamid.in1",
            direction=MessageDirection.INCOMING,
            wa_id="8613800000000",
            customer_name="张三",
            body_text="你好",
            msg_type="text",
            status="received",
            received_at=datetime.utcnow() - timedelta(minutes=minutes_ago),
        )
    )
    db.commit()
    db.close()
    return account


def test_send_text_in_window(client, monkeypatch):
    _seed_inbound(client, minutes_ago=60)
    sent = {}

    def fake_send(pnid, token, to, body):
        sent.update({"pnid": pnid, "to": to, "body": body})
        return "wamid.sent1"

    monkeypatch.setattr(whatsapp_api, "send_text", fake_send)
    resp = client.post(
        "/whatsapp/1/8613800000000/send",
        data={"kind": "text", "body": "您好，K400 有现货"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert sent["to"] == "8613800000000"
    assert sent["body"] == "您好，K400 有现货"
    db = SessionLocal()
    row = (
        db.query(WhatsappMessage)
        .filter(WhatsappMessage.direction == MessageDirection.OUTGOING)
        .first()
    )
    assert row.provider_id == "wamid.sent1"
    assert row.status == "sent"
    assert row.category == "service"
    db.close()


def test_send_text_outside_window_rejected(client, monkeypatch):
    _seed_inbound(client, minutes_ago=60 * 25)  # window closed
    called = {}

    def fake_send(*args, **kwargs):
        called["yes"] = True
        return "wamid.x"

    monkeypatch.setattr(whatsapp_api, "send_text", fake_send)
    resp = client.post(
        "/whatsapp/1/8613800000000/send",
        data={"kind": "text", "body": "您好"},
    )
    assert resp.status_code == 400
    assert "窗口已关闭" in resp.text
    assert "yes" not in called
    db = SessionLocal()
    assert (
        db.query(WhatsappMessage)
        .filter(WhatsappMessage.direction == MessageDirection.OUTGOING)
        .count()
        == 0
    )
    db.close()


def test_send_template_outside_window(client, monkeypatch):
    _seed_inbound(client, minutes_ago=60 * 25)
    db = SessionLocal()
    db.add(
        WhatsappTemplate(
            account_id=1,
            meta_template_id="tpl-1",
            name="follow_up",
            language="en_US",
            category="UTILITY",
            components_json=json.dumps(
                [{"type": "BODY", "text": "Hello {{1}}, following up on {{2}}."}]
            ),
            status="APPROVED",
        )
    )
    db.commit()
    db.close()
    sent = {}

    def fake_send_template(pnid, token, to, name, language, params):
        sent.update(
            {"pnid": pnid, "to": to, "name": name, "language": language, "params": params}
        )
        return "wamid.tpl1"

    monkeypatch.setattr(whatsapp_api, "send_template", fake_send_template)
    resp = client.post(
        "/whatsapp/1/8613800000000/send",
        data={
            "kind": "template",
            "template_name": "follow_up",
            "template_language": "en_US",
            "param1": "David",
            "param2": "K400",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert sent["params"] == ["David", "K400"]
    db = SessionLocal()
    row = (
        db.query(WhatsappMessage)
        .filter(WhatsappMessage.direction == MessageDirection.OUTGOING)
        .first()
    )
    assert row.status == "sent"
    assert row.category == "utility"
    assert row.body_text == "Hello David, following up on K400."
    db.close()


def test_send_pending_template_rejected(client, monkeypatch):
    _seed_inbound(client, minutes_ago=60)
    db = SessionLocal()
    db.add(
        WhatsappTemplate(
            account_id=1,
            name="follow_up",
            language="en_US",
            category="UTILITY",
            status="PENDING",
        )
    )
    db.commit()
    db.close()
    called = {}

    def fake_send_template(*args, **kwargs):
        called["yes"] = True
        return "wamid.x"

    monkeypatch.setattr(whatsapp_api, "send_template", fake_send_template)
    resp = client.post(
        "/whatsapp/1/8613800000000/send",
        data={
            "kind": "template",
            "template_name": "follow_up",
            "template_language": "en_US",
        },
    )
    assert resp.status_code == 400
    assert "yes" not in called


def test_send_meta_error_writes_failed_row(client, monkeypatch):
    _seed_inbound(client, minutes_ago=60)

    def fake_send(*args, **kwargs):
        raise whatsapp_api.WhatsAppApiError("发送失败：对方号码未注册", 400, 131030)

    monkeypatch.setattr(whatsapp_api, "send_text", fake_send)
    resp = client.post(
        "/whatsapp/1/8613800000000/send",
        data={"kind": "text", "body": "您好"},
    )
    assert resp.status_code == 400
    assert "对方号码未注册" in resp.text
    db = SessionLocal()
    row = (
        db.query(WhatsappMessage)
        .filter(WhatsappMessage.direction == MessageDirection.OUTGOING)
        .first()
    )
    assert row.status == "failed"
    assert "对方号码未注册" in row.status_error
    db.close()


def test_send_network_timeout_keeps_queued_row(client, monkeypatch):
    _seed_inbound(client, minutes_ago=60)

    def fake_send(*args, **kwargs):
        raise whatsapp_api.WhatsAppApiError("发送失败：网络错误（ConnectTimeout）")

    monkeypatch.setattr(whatsapp_api, "send_text", fake_send)
    resp = client.post(
        "/whatsapp/1/8613800000000/send",
        data={"kind": "text", "body": "您好"},
    )
    assert resp.status_code == 400
    db = SessionLocal()
    row = (
        db.query(WhatsappMessage)
        .filter(WhatsappMessage.direction == MessageDirection.OUTGOING)
        .first()
    )
    assert row.status == "queued"
    db.close()


# ---- Display name ----

def test_submit_display_name(client, monkeypatch):
    db = SessionLocal()
    _make_account(db)
    db.close()
    called = {}

    def fake_submit(pnid, token, name):
        called.update({"pnid": pnid, "name": name})
        return {"success": True}

    monkeypatch.setattr(whatsapp_api, "submit_display_name", fake_submit)
    resp = client.post(
        "/whatsapp/accounts/1/display-name",
        data={"new_display_name": "GNKER Official"},
    )
    assert resp.status_code == 200
    assert called["name"] == "GNKER Official"
    db = SessionLocal()
    account = db.get(WhatsappAccount, 1)
    assert account.new_display_name == "GNKER Official"
    assert account.new_name_status == "PENDING_REVIEW"
    db.close()


def test_name_update_webhook_approved(client):
    db = SessionLocal()
    account = _make_account(db)
    account.new_display_name = "GNKER Official"
    account.new_name_status = "PENDING_REVIEW"
    db.add(account)
    db.commit()
    db.close()
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": WABA,
                "changes": [
                    {
                        "field": "phone_number_name_update",
                        "value": {
                            "display_phone_number": "8618046650018",
                            "phone_number_id": PNID,
                            "decision": "APPROVED",
                        },
                    }
                ],
            }
        ],
    }
    assert _post_webhook(client, payload).status_code == 200
    db = SessionLocal()
    account = db.get(WhatsappAccount, 1)
    assert account.display_name == "GNKER Official"
    assert account.name_status == "APPROVED"
    db.close()


def test_name_update_webhook_rejected(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": WABA,
                "changes": [
                    {
                        "field": "phone_number_name_update",
                        "value": {
                            "phone_number_id": PNID,
                            "decision": "REJECTED",
                            "rejection_reason": "名称与品牌不符",
                        },
                    }
                ],
            }
        ],
    }
    assert _post_webhook(client, payload).status_code == 200
    db = SessionLocal()
    account = db.get(WhatsappAccount, 1)
    assert account.new_name_status == "REJECTED"
    assert "名称与品牌不符" in account.last_sync_error
    db.close()


def test_reregister_requires_approved(client, monkeypatch):
    db = SessionLocal()
    account = _make_account(db)
    account.new_display_name = "GNKER Official"
    account.new_name_status = "PENDING_REVIEW"
    db.add(account)
    db.commit()
    db.close()
    called = {}

    def fake_register(pnid, token, pin):
        called["pin"] = pin
        return {"success": True}

    monkeypatch.setattr(whatsapp_api, "register_phone_number", fake_register)
    resp = client.post("/whatsapp/accounts/1/re-register", data={"pin": "123456"})
    assert resp.status_code == 400
    assert "pin" not in called

    db = SessionLocal()
    account = db.get(WhatsappAccount, 1)
    account.new_name_status = "APPROVED"
    db.add(account)
    db.commit()
    db.close()
    resp = client.post("/whatsapp/accounts/1/re-register", data={"pin": "123456"})
    assert resp.status_code == 200
    assert called["pin"] == "123456"
    db = SessionLocal()
    account = db.get(WhatsappAccount, 1)
    assert account.display_name == "GNKER Official"
    assert account.new_display_name == ""
    db.close()


# ---- Templates ----

def test_template_sync_writes_rows(client, monkeypatch):
    db = SessionLocal()
    _make_account(db)
    db.close()

    def fake_get_phone(pnid, token):
        return {
            "verified_name": "GNKER",
            "name_status": "APPROVED",
            "display_phone_number": "+86 180 4665 0018",
            "status": "CONNECTED",
        }

    def fake_list_templates(waba_id, token, limit=100):
        return [
            {
                "id": "tpl-1",
                "name": "follow_up",
                "language": "en_US",
                "category": "UTILITY",
                "status": "APPROVED",
                "components": [{"type": "BODY", "text": "Hello {{1}}"}],
                "quality_score": "HIGH",
            }
        ]

    monkeypatch.setattr(whatsapp_api, "get_phone_number", fake_get_phone)
    monkeypatch.setattr(whatsapp_api, "list_templates", fake_list_templates)
    resp = client.post("/whatsapp/accounts/1/refresh", follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    row = db.query(WhatsappTemplate).first()
    assert row.name == "follow_up"
    assert row.status == "APPROVED"
    assert "Hello {{1}}" in row.components_json
    account = db.get(WhatsappAccount, 1)
    assert account.status == "CONNECTED"
    db.close()


def test_template_create_calls_meta(client, monkeypatch):
    db = SessionLocal()
    _make_account(db)
    db.close()
    called = {}

    def fake_create(waba_id, token, name, language, category, body):
        called.update({"name": name, "category": category, "body": body})
        return {"id": "tpl-9", "status": "PENDING", "category": category}

    monkeypatch.setattr(whatsapp_api, "create_template", fake_create)
    resp = client.post(
        "/whatsapp/templates",
        data={
            "account_id": "1",
            "name": "follow_up",
            "language": "en_US",
            "category": "UTILITY",
            "body": "Hello {{1}}, following up.",
        },
    )
    assert resp.status_code == 200
    assert called["name"] == "follow_up"
    db = SessionLocal()
    row = db.query(WhatsappTemplate).first()
    assert row.meta_template_id == "tpl-9"
    assert row.status == "PENDING"
    db.close()


def test_template_update_webhook(client):
    db = SessionLocal()
    account = _make_account(db)
    db.add(
        WhatsappTemplate(
            account_id=account.id,
            meta_template_id="tpl-1",
            name="follow_up",
            language="en_US",
            category="UTILITY",
            status="PENDING",
        )
    )
    db.commit()
    db.close()
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": WABA,
                "changes": [
                    {
                        "field": "message_template_status_update",
                        "value": {
                            "message_template_id": "tpl-1",
                            "message_template_name": "follow_up",
                            "message_template_language": "en_US",
                            "event": "APPROVED",
                        },
                    }
                ],
            }
        ],
    }
    assert _post_webhook(client, payload).status_code == 200
    db = SessionLocal()
    row = db.query(WhatsappTemplate).first()
    assert row.status == "APPROVED"
    db.close()


# ---- Accounts ----

def test_add_account_saves_encrypted_token(client, monkeypatch):
    def fake_get_phone(pnid, token):
        return {"verified_name": "GNKER", "name_status": "APPROVED"}

    def fake_list_templates(waba_id, token, limit=100):
        return []

    monkeypatch.setattr(whatsapp_api, "get_phone_number", fake_get_phone)
    monkeypatch.setattr(whatsapp_api, "list_templates", fake_list_templates)
    resp = client.post(
        "/whatsapp/accounts",
        data={
            "name": "GNKER 销售",
            "phone_number": "+86 18046650018",
            "phone_number_id": PNID,
            "waba_id": WABA,
            "access_token_value": "secret-token-123",
        },
    )
    assert resp.status_code == 200
    db = SessionLocal()
    account = db.query(WhatsappAccount).first()
    assert account.phone_number == "8618046650018"
    assert "secret-token-123" not in (account.credentials_encrypted or "")
    from app.services.whatsapp_sync import get_credentials

    assert get_credentials(account)["access_token"] == "secret-token-123"
    db.close()


def test_add_duplicate_account_rejected(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    resp = client.post(
        "/whatsapp/accounts",
        data={
            "name": "重复",
            "phone_number": "8618046650018",
            "phone_number_id": "999999999999999",
            "waba_id": WABA,
            "access_token_value": "x",
        },
    )
    assert resp.status_code == 400
    assert "已经加过" in resp.text


# ---- Worker fallback ----

def test_worker_fallback_refreshes_pending_and_cleans_events(client, monkeypatch):
    from app.services.whatsapp_sync import worker_fallback

    db = SessionLocal()
    account = _make_account(db)
    account.new_name_status = "PENDING_REVIEW"
    db.add(account)
    db.add(
        WhatsappTemplate(
            account_id=account.id, name="follow_up", language="en_US",
            category="UTILITY", status="PENDING",
        )
    )
    old = WhatsappWebhookEvent(
        event_type="message",
        payload_json="{}",
        received_at=datetime.utcnow() - timedelta(days=40),
    )
    db.add(old)
    db.commit()
    db.close()

    def fake_get_phone(pnid, token):
        return {"verified_name": "GNKER", "name_status": "APPROVED"}

    def fake_list_templates(waba_id, token, limit=100):
        return []

    monkeypatch.setattr(whatsapp_api, "get_phone_number", fake_get_phone)
    monkeypatch.setattr(whatsapp_api, "list_templates", fake_list_templates)
    db = SessionLocal()
    stats = worker_fallback(db)
    assert stats["refreshed"] == 1
    assert stats["events_cleaned"] == 1
    assert db.query(WhatsappWebhookEvent).count() == 0
    db.close()


# ---- Migration round-trip ----

def test_migration_upgrade_downgrade_upgrade(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    db_file = tmp_path / "mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))

    command.upgrade(cfg, "head")
    insp = inspect(__import__("sqlalchemy").create_engine(f"sqlite:///{db_file}"))
    tables = set(insp.get_table_names())
    assert "whatsapp_accounts" in tables
    assert "whatsapp_messages" in tables
    assert "whatsapp_templates" in tables
    assert "whatsapp_webhook_events" in tables

    # Downgrade to the revision BEFORE the WhatsApp migration — NOT
    # "-1": another migration may sit on top of it (f69ba8dc9e3b did
    # from 2026-11-29), and "-1" from head would then stop one short
    # and leave the WhatsApp tables in place.
    command.downgrade(cfg, "d8f3a1c5e907")
    insp = inspect(__import__("sqlalchemy").create_engine(f"sqlite:///{db_file}"))
    tables = set(insp.get_table_names())
    assert "whatsapp_accounts" not in tables
    assert "whatsapp_messages" not in tables

    command.upgrade(cfg, "head")
    insp = inspect(__import__("sqlalchemy").create_engine(f"sqlite:///{db_file}"))
    tables = set(insp.get_table_names())
    assert "whatsapp_accounts" in tables
    assert "whatsapp_messages" in tables


# ---- Outbound initiation ("new conversation") ----

def test_parse_e164():
    assert parse_e164("+86 138 0000 0000") == "8613800000000"
    assert parse_e164("008613800000000") == "8613800000000"
    assert parse_e164("13800000000") == "8613800000000"  # 11-digit mobile -> +86
    assert parse_e164("+1 415 555 0132") == "14155550132"
    assert parse_e164("+86-138-0000-0000") == "8613800000000"
    assert parse_e164("abc") is None
    assert parse_e164("12345") is None  # too short, no country code
    assert parse_e164("01234567890") is None  # leading zero
    assert parse_e164("") is None
    assert parse_e164("+86 13800000000000000") is None  # too long


def test_new_conversation_page_renders(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    resp = client.get("/whatsapp/new")
    assert resp.status_code == 200
    assert "新对话" in resp.text
    assert "手机号" in resp.text


def test_new_conversation_no_accounts(client):
    resp = client.post("/whatsapp/new", data={"phone": "+86 13800000000"})
    assert resp.status_code == 400
    assert "还没有接入" in resp.text


def test_new_conversation_invalid_phone(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    for bad in ("abc", "12345", "01234567890", ""):
        resp = client.post("/whatsapp/new", data={"phone": bad})
        assert resp.status_code == 400, bad
        assert "号码格式不对" in resp.text


def test_new_conversation_creates_and_opens(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    resp = client.post(
        "/whatsapp/new",
        data={"phone": "+86 13800000001"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/whatsapp/1/8613800000001?new=1"
    resp = client.get("/whatsapp/1/8613800000001?new=1")
    assert resp.status_code == 200
    assert "新对话已创建" in resp.text
    assert "窗口已关闭" in resp.text
    assert "这个对话还没有消息" in resp.text
    # Free text is disabled outside the window; templates stay usable.
    assert 'name="body"' in resp.text
    assert resp.text.count("disabled") >= 1


def test_new_conversation_existing_redirects(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    assert _post_webhook(client, _inbound_payload()).status_code == 200
    resp = client.post(
        "/whatsapp/new",
        data={"phone": "13800000000"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/whatsapp/1/8613800000000?existing=1"
    resp = client.get("/whatsapp/1/8613800000000?existing=1")
    assert "已有对话" in resp.text


def test_new_conversation_matches_person(client):
    db = SessionLocal()
    _make_account(db)
    company = Company(name="测试公司")
    db.add(company)
    db.flush()
    db.add(Person(company_id=company.id, name="王五", phone="+86 13800000002"))
    db.commit()
    db.close()
    resp = client.post(
        "/whatsapp/new",
        data={"phone": "+86 13800000002"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    resp = client.get("/whatsapp/1/8613800000002?new=1")
    assert resp.status_code == 200
    assert "王五" in resp.text
    assert "测试公司" in resp.text


# ---- Marketing template consent ----

def _make_template(db, name, category, status="APPROVED"):
    db.add(
        WhatsappTemplate(
            account_id=1,
            meta_template_id=f"tpl-{name}",
            name=name,
            language="en_US",
            category=category,
            status=status,
            components_json=json.dumps(
                [{"type": "BODY", "text": "Hello {{1}}"}], ensure_ascii=False
            ),
        )
    )
    db.commit()


def test_marketing_template_needs_consent(client, monkeypatch):
    _seed_inbound(client, minutes_ago=60 * 25)  # window closed
    db = SessionLocal()
    _make_template(db, "promo_sale", "MARKETING")
    db.close()

    def fake_send_template(*args, **kwargs):
        return "wamid.tpl1"

    monkeypatch.setattr(whatsapp_api, "send_template", fake_send_template)
    # No consent -> refused, nothing sent.
    resp = client.post(
        "/whatsapp/1/8613800000000/send",
        data={"kind": "template", "template_name": "promo_sale"},
    )
    assert resp.status_code == 400
    assert "事先同意" in resp.text
    # With consent -> sent.
    resp = client.post(
        "/whatsapp/1/8613800000000/send",
        data={
            "kind": "template",
            "template_name": "promo_sale",
            "param1": "王五",
            "marketing_consent": "on",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    db = SessionLocal()
    row = (
        db.query(WhatsappMessage)
        .filter(WhatsappMessage.msg_type == "template")
        .first()
    )
    assert row is not None
    assert row.status == "sent"
    db.close()


def test_utility_template_needs_no_consent(client, monkeypatch):
    _seed_inbound(client, minutes_ago=60 * 25)
    db = SessionLocal()
    _make_template(db, "follow_up", "UTILITY")
    db.close()

    def fake_send_template(*args, **kwargs):
        return "wamid.tpl2"

    monkeypatch.setattr(whatsapp_api, "send_template", fake_send_template)
    resp = client.post(
        "/whatsapp/1/8613800000000/send",
        data={"kind": "template", "template_name": "follow_up"},
        follow_redirects=False,
    )
    assert resp.status_code == 303


# ---- wa.me handoff ("continue on the phone") ----

def test_handoff_records_note_and_redirects_to_wame(client):
    from urllib.parse import unquote, urlparse

    _seed_inbound(client, minutes_ago=60)
    resp = client.post(
        "/whatsapp/1/8613800000000/handoff", follow_redirects=False
    )
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert loc.startswith("https://wa.me/8613800000000?text=")
    assert (
        unquote(urlparse(loc).query.split("text=", 1)[1])
        == "您好，我是 GNKER，换这个号码继续跟您聊。"
    )
    db = SessionLocal()
    row = (
        db.query(WhatsappMessage)
        .filter(WhatsappMessage.msg_type == "system")
        .first()
    )
    assert row is not None
    assert row.body_text == "已转手机继续聊"
    assert row.is_read is True
    assert row.status == "system"
    # The system note is not an unread message: the only unread
    # incoming row is the seeded one from the customer.
    assert (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.direction == MessageDirection.INCOMING,
            WhatsappMessage.is_read == False,  # noqa: E712
        )
        .count()
        == 1
    )
    db.close()
    # The detail page shows the handoff pill + button + hint.
    resp = client.get("/whatsapp/1/8613800000000")
    assert resp.status_code == 200
    assert "已转手机继续聊" in resp.text
    assert "wa-sys" in resp.text
    assert "在手机上继续聊" in resp.text
    assert "188 手机" in resp.text


def test_handoff_button_hidden_without_number(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    resp = client.get("/whatsapp/1/abc")
    assert resp.status_code == 200
    assert "在手机上继续聊" not in resp.text


# ---- Chat UI: bubbles, ticks, emoji, day separators ----

def test_chat_ui_bubbles_ticks_emoji(client):
    db = SessionLocal()
    account = _make_account(db)
    base = datetime.utcnow() - timedelta(hours=2)
    db.add(
        WhatsappMessage(
            account_id=account.id,
            provider_id="wamid.in1",
            direction=MessageDirection.INCOMING,
            wa_id="8613800000000",
            customer_name="张三",
            body_text="你好 😊 请问 K400 有货吗",
            msg_type="text",
            status="received",
            received_at=base,
        )
    )
    for i, status in enumerate(("sent", "delivered", "read")):
        db.add(
            WhatsappMessage(
                account_id=account.id,
                provider_id=f"wamid.out{i}",
                direction=MessageDirection.OUTGOING,
                wa_id="8613800000000",
                body_text=f"回复 {i}",
                msg_type="text",
                status=status,
                created_at=base + timedelta(minutes=5 + i),
            )
        )
    db.commit()
    db.close()
    resp = client.get("/whatsapp/1/8613800000000")
    assert resp.status_code == 200
    assert "wa-thread-wrap" in resp.text
    assert "wa-day" in resp.text  # date separator
    assert "😊" in resp.text  # emoji renders
    assert "wa-in" in resp.text and "wa-out" in resp.text
    assert resp.text.count('<span class="wa-tick') == 3  # sent + delivered + read
    assert '<span class="wa-tick read"' in resp.text  # read = blue double tick
    assert "emoji-panel" in resp.text and "emoji-btn" in resp.text
    # Outgoing bubbles come after the incoming one (chronological).
    assert resp.text.index("你好") < resp.text.index("回复 0")


def test_window_closed_ui(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    resp = client.get("/whatsapp/1/8613800000000")
    assert resp.status_code == 200
    assert "窗口已关闭" in resp.text
    assert "只能发已批准的模板消息" in resp.text
    assert "模板消息" in resp.text
