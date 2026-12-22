"""WhatsApp template broadcasts (batch 2) with cost guardrails.

Owner decision 2026-12-22: switch default OFF, monthly cap
default $0 — nothing may spend money until the owner raises the
cap. Every Graph call is mocked; no real message is ever sent.
"""

import hashlib
import hmac
import json
from datetime import datetime, timedelta

import pytest

from app.config import settings
from app.database import SessionLocal
from app.models import (
    User,
    UserRole,
    WhatsappAccount,
    WhatsappBroadcast,
    WhatsappBroadcastRecipient,
    WhatsappConversation,
    WhatsappMessage,
    WhatsappTemplate,
)
from app.services import whatsapp_api, whatsapp_broadcast
from app.services.crypto import encrypt_str
from app.services.passwords import hash_password
from app.services.sessions import COOKIE_NAME, make_session_cookie
from app.services.whatsapp_pricing import market_for, price_recipient

TEST_SECRET = "test-app-secret"
PNID = "123456789012345"
WABA = "987654321098765"


@pytest.fixture(autouse=True)
def _whatsapp_settings(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", TEST_SECRET)
    monkeypatch.setattr(settings, "whatsapp_verify_token", "test-verify-token")
    yield


@pytest.fixture()
def sent_calls(monkeypatch):
    """Mock the Graph send; records (pnid, to, template, lang, params)."""
    calls = []

    def fake_send_template(phone_number_id, token, to_wa_id, name, language, params):
        calls.append(
            {
                "phone_number_id": phone_number_id,
                "token": token,
                "to": to_wa_id,
                "name": name,
                "language": language,
                "params": list(params),
            }
        )
        return f"wamid.fake{len(calls)}"

    monkeypatch.setattr(whatsapp_api, "send_template", fake_send_template)
    return calls


def _make_account(db):
    account = WhatsappAccount(
        name="GNKER 销售",
        phone_number="8618046650018",
        phone_number_id=PNID,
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


def _make_template(db, account, category="UTILITY", body="Hello {{1}}, update: {{2}}"):
    template = WhatsappTemplate(
        account_id=account.id,
        name="gnker_follow_up",
        language="en",
        category=category,
        status="APPROVED",
        components_json=json.dumps([{"type": "BODY", "text": body}]),
    )
    db.add(template)
    db.commit()
    db.refresh(template)
    return template


def _make_member_client(client):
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
    return client


def _status_payload(wamid, status):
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
                                "phone_number_id": PNID,
                            },
                            "statuses": [
                                {
                                    "id": wamid,
                                    "status": status,
                                    "timestamp": str(
                                        int(datetime.utcnow().timestamp())
                                    ),
                                    "recipient_id": "491701234567",
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def _post_webhook(client, payload):
    raw = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(
        TEST_SECRET.encode(), raw, hashlib.sha256
    ).hexdigest()
    return client.post(
        "/api/whatsapp/webhook",
        content=raw,
        headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )


# ---- Pricing buckets ----

@pytest.mark.parametrize(
    "wa_id,bucket,marketing,utility",
    [
        ("491701234567", "DE", 0.1365, 0.0550),
        ("31612345678", "NL", 0.1597, 0.0500),
        ("33612345678", "FR", 0.0859, 0.0300),
        ("393331234567", "IT", 0.0795, 0.0300),
        ("447911123456", "GB", 0.0635, 0.0220),
        ("436641234567", "WEST_EU", 0.0592, 0.0171),   # AT
        ("353871234567", "WEST_EU", 0.0592, 0.0171),   # IE (3-digit code)
        ("48601234567", "CEE", 0.0860, 0.0212),        # PL
        ("420601123456", "CEE", 0.0860, 0.0212),       # CZ
        ("919876543210", "IN", 0.0118, 0.0014),
        ("971501234567", "AE", 0.0576, 0.0157),
        ("966501234567", "SA", 0.0576, 0.0107),
        ("61412345678", "APAC", 0.0842, 0.0113),       # AU
        ("819012345678", "APAC", 0.0842, 0.0113),      # JP
        ("5511987654321", "OTHER", 0.0604, 0.0077),    # BR unlisted
        ("201012345678", "OTHER", 0.0604, 0.0077),     # EG unlisted
    ],
)
def test_pricing_buckets(wa_id, bucket, marketing, utility):
    assert market_for(wa_id)[0] == bucket
    assert price_recipient(wa_id, "MARKETING")["unit_price_usd"] == marketing
    assert price_recipient(wa_id, "UTILITY")["unit_price_usd"] == utility
    assert price_recipient(wa_id, "MARKETING")["skip_reason"] == ""


def test_us_marketing_skipped_utility_priced():
    marketing = price_recipient("12125551234", "MARKETING")
    assert marketing["bucket"] == "NORTH_AMERICA"
    assert marketing["unit_price_usd"] == 0.0
    assert "不向美国号码投递" in marketing["skip_reason"]
    utility = price_recipient("12125551234", "UTILITY")
    assert utility["unit_price_usd"] == 0.0034
    assert utility["skip_reason"] == ""


def test_authentication_priced_as_utility():
    assert price_recipient("491701234567", "AUTHENTICATION")["unit_price_usd"] == 0.0550


# ---- Settings defaults (the $0 guarantee) ----

def test_settings_default_off_cap_zero(client):
    db = SessionLocal()
    settings_ = whatsapp_broadcast.get_broadcast_settings(db)
    assert settings_ == {
        "enabled": False,
        "monthly_cap_usd": 0.0,
        "per_send_limit": 200,
    }
    db.close()
    resp = client.get("/whatsapp/broadcasts")
    assert resp.status_code == 200
    assert "关闭（默认）" in resp.text
    assert "$0 = 禁止发送" in resp.text


# ---- Estimate math + creation ----

def test_create_broadcast_estimate_and_skips(client):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account, category="MARKETING")
    broadcast = whatsapp_broadcast.create_broadcast(
        db, account.id, template, ["Anna", "shipped"],
        ["491701234567", "447911123456", "12125551234", "491701234567"],
        created_by=1,
    )
    # DE marketing 0.1365 + GB marketing 0.0635; US skipped; dup removed.
    assert broadcast.estimated_cost_usd == 0.2
    assert broadcast.recipient_count == 3
    assert broadcast.status == "draft"
    recipients = (
        db.query(WhatsappBroadcastRecipient)
        .filter(WhatsappBroadcastRecipient.broadcast_id == broadcast.id)
        .order_by(WhatsappBroadcastRecipient.id.asc())
        .all()
    )
    assert [r.status for r in recipients] == ["pending", "pending", "skipped"]
    assert recipients[0].market_label == "德国"
    assert recipients[0].country_code == "49"
    assert "不向美国号码投递" in recipients[2].error
    db.close()


def test_create_broadcast_per_send_limit(client):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account)
    whatsapp_broadcast.save_broadcast_settings(db, False, 0, 2)
    with pytest.raises(ValueError, match="单次上限"):
        whatsapp_broadcast.create_broadcast(
            db, account.id, template, ["a", "b"],
            ["491701234567", "447911123456", "33612345678"],
            created_by=1,
        )
    db.close()


# ---- Guardrails: nothing sends at cap $0 / switch off ----

def test_cap_zero_blocks_send_no_graph_call(client, sent_calls):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account)
    broadcast = whatsapp_broadcast.create_broadcast(
        db, account.id, template, ["Anna", "hi"], ["491701234567"], created_by=1
    )
    # Switch ON but cap still $0: still blocked.
    whatsapp_broadcast.save_broadcast_settings(db, True, 0, 200)
    result = whatsapp_broadcast.run_broadcast(db, broadcast.id)
    assert result["sent"] == 0
    assert "上限是 $0" in result["blocked_reason"]
    assert sent_calls == []
    db.refresh(broadcast)
    assert broadcast.status == "blocked"
    recipient = db.query(WhatsappBroadcastRecipient).one()
    assert recipient.status == "pending"
    db.close()


def test_switch_off_blocks_send_no_graph_call(client, sent_calls):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account)
    broadcast = whatsapp_broadcast.create_broadcast(
        db, account.id, template, ["Anna", "hi"], ["491701234567"], created_by=1
    )
    # Cap raised but switch OFF: still blocked.
    whatsapp_broadcast.save_broadcast_settings(db, False, 50, 200)
    result = whatsapp_broadcast.run_broadcast(db, broadcast.id)
    assert result["sent"] == 0
    assert "开关是关的" in result["blocked_reason"]
    assert sent_calls == []
    db.close()


def test_estimate_over_remaining_cap_blocks(client, sent_calls):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account, category="MARKETING")
    broadcast = whatsapp_broadcast.create_broadcast(
        db, account.id, template, ["Anna", "hi"],
        ["491701234567", "31612345678"], created_by=1,
    )
    # Estimate 0.1365 + 0.1597 = 0.2962 > cap 0.20.
    whatsapp_broadcast.save_broadcast_settings(db, True, 0.20, 200)
    result = whatsapp_broadcast.run_broadcast(db, broadcast.id)
    assert result["sent"] == 0
    assert "超过本月剩余额度" in result["blocked_reason"]
    assert sent_calls == []
    db.close()


def test_mid_send_cap_stop(client, sent_calls):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account, category="MARKETING")
    # Three DE marketing at 0.1365; cap fits the full estimate so
    # the run starts, then a prior same-month spend appears via a
    # first broadcast... simpler: cap exactly 2 recipients and
    # shrink it after the first send through the mock.
    broadcast = whatsapp_broadcast.create_broadcast(
        db, account.id, template, ["Anna", "hi"],
        ["491701234561", "491701234562", "491701234563"], created_by=1,
    )
    whatsapp_broadcast.save_broadcast_settings(db, True, 1.00, 200)

    real_fake = whatsapp_api.send_template
    calls = {"n": 0}

    def shrinking_send(*args, **kwargs):
        result = real_fake(*args, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            # Owner lowers the cap mid-send to just above spend so far.
            whatsapp_broadcast.save_broadcast_settings(db, True, 0.20, 200)
        return result

    import app.services.whatsapp_broadcast as broadcast_module
    original = broadcast_module.whatsapp_api.send_template
    broadcast_module.whatsapp_api.send_template = shrinking_send
    try:
        result = whatsapp_broadcast.run_broadcast(db, broadcast.id)
    finally:
        broadcast_module.whatsapp_api.send_template = original
    assert result["sent"] == 1
    assert "中途停止" in result["blocked_reason"]
    statuses = [
        r.status
        for r in db.query(WhatsappBroadcastRecipient)
        .order_by(WhatsappBroadcastRecipient.id.asc())
        .all()
    ]
    assert statuses == ["sent", "pending", "pending"]
    db.refresh(broadcast)
    assert broadcast.status == "blocked"
    db.close()


# ---- Successful send (mocked Graph) ----

def test_send_success_payload_and_conversation(client, sent_calls):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account)
    broadcast = whatsapp_broadcast.create_broadcast(
        db, account.id, template, ["Anna", "your order shipped"],
        ["491701234567", "447911123456"], created_by=1,
    )
    whatsapp_broadcast.save_broadcast_settings(db, True, 5, 200)
    result = whatsapp_broadcast.run_broadcast(db, broadcast.id)
    assert result == {"sent": 2, "failed": 0, "blocked_reason": "", "status": "done"}
    # Variable substitution payload shape: params in {{1}}, {{2}} order.
    assert sent_calls[0]["to"] == "491701234567"
    assert sent_calls[0]["name"] == "gnker_follow_up"
    assert sent_calls[0]["language"] == "en"
    assert sent_calls[0]["params"] == ["Anna", "your order shipped"]
    recipients = db.query(WhatsappBroadcastRecipient).all()
    assert all(r.status == "sent" and r.wa_message_id for r in recipients)
    assert all(r.sent_at is not None for r in recipients)
    messages = db.query(WhatsappMessage).all()
    assert len(messages) == 2
    assert messages[0].body_text == "Hello Anna, update: your order shipped"
    assert messages[0].msg_type == "template"
    conversations = db.query(WhatsappConversation).all()
    assert len(conversations) == 2
    assert all(c.status == "following" for c in conversations)
    # Month-to-date estimate = DE utility 0.055 + GB utility 0.022.
    assert whatsapp_broadcast.month_to_date_spend(db) == 0.077
    db.close()


def test_send_failure_recorded_and_continues(client, monkeypatch):
    def flaky_send(phone_number_id, token, to_wa_id, name, language, params):
        if to_wa_id == "491701234567":
            raise whatsapp_api.WhatsAppApiError("Meta 拒绝：模板已暂停")
        return "wamid.ok"

    monkeypatch.setattr(whatsapp_api, "send_template", flaky_send)
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account)
    broadcast = whatsapp_broadcast.create_broadcast(
        db, account.id, template, ["Anna", "hi"],
        ["491701234567", "447911123456"], created_by=1,
    )
    whatsapp_broadcast.save_broadcast_settings(db, True, 5, 200)
    result = whatsapp_broadcast.run_broadcast(db, broadcast.id)
    assert result["sent"] == 1 and result["failed"] == 1
    assert result["status"] == "done"
    failed = (
        db.query(WhatsappBroadcastRecipient)
        .filter(WhatsappBroadcastRecipient.status == "failed")
        .one()
    )
    assert "模板已暂停" in failed.error
    # Failed does not count against the cap estimate.
    assert whatsapp_broadcast.month_to_date_spend(db) == 0.022
    db.close()


def test_month_to_date_excludes_old_and_unsent(client):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account)
    broadcast = whatsapp_broadcast.create_broadcast(
        db, account.id, template, ["Anna", "hi"],
        ["491701234567", "447911123456", "33612345678"], created_by=1,
    )
    recipients = (
        db.query(WhatsappBroadcastRecipient)
        .order_by(WhatsappBroadcastRecipient.id.asc())
        .all()
    )
    now = datetime.utcnow()
    recipients[0].status = "delivered"
    recipients[0].sent_at = now
    recipients[1].status = "read"
    recipients[1].sent_at = now - timedelta(days=40)  # last month-ish
    recipients[2].status = "pending"
    db.commit()
    # Only the DE utility recipient sent this month counts.
    assert whatsapp_broadcast.month_to_date_spend(db, now) == 0.055
    db.close()


# ---- Webhook status updates recipient ----

def test_webhook_status_updates_recipient(client, sent_calls):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account)
    broadcast = whatsapp_broadcast.create_broadcast(
        db, account.id, template, ["Anna", "hi"], ["491701234567"], created_by=1
    )
    whatsapp_broadcast.save_broadcast_settings(db, True, 5, 200)
    whatsapp_broadcast.run_broadcast(db, broadcast.id)
    recipient = db.query(WhatsappBroadcastRecipient).one()
    wamid = recipient.wa_message_id
    db.close()

    assert _post_webhook(client, _status_payload(wamid, "delivered")).status_code == 200
    db = SessionLocal()
    assert db.query(WhatsappBroadcastRecipient).one().status == "delivered"
    assert db.query(WhatsappMessage).one().status == "delivered"
    db.close()

    assert _post_webhook(client, _status_payload(wamid, "read")).status_code == 200
    db = SessionLocal()
    assert db.query(WhatsappBroadcastRecipient).one().status == "read"
    db.close()

    # A late failed receipt never overwrites read.
    payload = _status_payload(wamid, "failed")
    payload["entry"][0]["changes"][0]["value"]["statuses"][0]["errors"] = [
        {"title": "Message undeliverable"}
    ]
    assert _post_webhook(client, payload).status_code == 200
    db = SessionLocal()
    assert db.query(WhatsappBroadcastRecipient).one().status == "read"
    db.close()


# ---- UI flow + admin gates ----

def test_preview_shows_estimate_and_block_reason(client):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account, category="MARKETING")
    account_id, template_id = account.id, template.id
    db.close()
    resp = client.post(
        "/whatsapp/broadcasts/preview",
        data={
            "account_id": account_id,
            "template_id": template_id,
            "variables_json": json.dumps(["Anna", "hi"]),
            "pasted_numbers": "+49 170 1234567\n+1 212 555 1234",
            "marketing_consent": "on",
        },
    )
    assert resp.status_code == 200
    assert "预计总费用" in resp.text
    assert "$0.14" in resp.text  # DE marketing 0.1365 rounds to 0.14
    assert "跳过 1 人" in resp.text
    assert "不向美国号码投递" in resp.text
    # Default guardrails: switch off blocks, button disabled.
    assert "群发开关是关的" in resp.text
    assert "确认发送（已拦截）" in resp.text


def test_create_draft_via_ui_then_detail_blocked(client, sent_calls):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account)
    account_id, template_id = account.id, template.id
    db.close()
    resp = client.post(
        "/whatsapp/broadcasts",
        data={
            "account_id": account_id,
            "template_id": template_id,
            "variables_json": json.dumps(["Anna", "hi"]),
            "wa_ids_json": json.dumps(["491701234567"]),
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    detail_url = resp.headers["location"]
    resp = client.get(detail_url)
    assert resp.status_code == 200
    assert "草稿" in resp.text
    assert "现在不能发送" in resp.text
    assert sent_calls == []


def test_non_admin_blocked_from_settings_and_send(client, sent_calls):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account)
    broadcast = whatsapp_broadcast.create_broadcast(
        db, account.id, template, ["Anna", "hi"], ["491701234567"], created_by=1
    )
    broadcast_id = broadcast.id
    db.close()
    _make_member_client(client)
    resp = client.post(
        "/whatsapp/broadcasts/settings",
        data={"enabled": "on", "monthly_cap_usd": "100", "per_send_limit": "200"},
    )
    assert resp.status_code == 403
    resp = client.post(f"/whatsapp/broadcasts/{broadcast_id}/send")
    assert resp.status_code == 403
    assert sent_calls == []
    db = SessionLocal()
    settings_ = whatsapp_broadcast.get_broadcast_settings(db)
    assert settings_["enabled"] is False
    assert settings_["monthly_cap_usd"] == 0.0
    db.close()


def test_admin_settings_save_and_send_via_ui(client, sent_calls):
    db = SessionLocal()
    account = _make_account(db)
    template = _make_template(db, account)
    broadcast = whatsapp_broadcast.create_broadcast(
        db, account.id, template, ["Anna", "hi"], ["491701234567"], created_by=1
    )
    broadcast_id = broadcast.id
    db.close()
    resp = client.post(
        "/whatsapp/broadcasts/settings",
        data={"enabled": "on", "monthly_cap_usd": "5", "per_send_limit": "200"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    resp = client.post(
        f"/whatsapp/broadcasts/{broadcast_id}/send", follow_redirects=False
    )
    assert resp.status_code == 303
    assert len(sent_calls) == 1
    resp = client.get(f"/whatsapp/broadcasts/{broadcast_id}")
    assert "已完成" in resp.text
    assert "已发送" in resp.text
