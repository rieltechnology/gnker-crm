"""WhatsApp automation + AI auto-reply (batch 3), default OFF.

Master switch default OFF; welcome / keyword / AI separately
switchable, all default OFF. Auto-replies are free-form text inside
the 24h window only (never template sends, no spend); AI answers
only from the KB, never prices/cert claims, hands off to a human
(note + email alert) when it cannot. Graph, AI and mail are all
mocked — no real message is ever sent.
"""

import hashlib
import hmac
import json
from datetime import datetime

import pytest

from app.config import settings
from app.database import SessionLocal
from app.models import (
    MessageDirection,
    Product,
    User,
    UserRole,
    WhatsappAccount,
    WhatsappConversation,
    WhatsappMessage,
)
from app.services import ai_chain, whatsapp_api, whatsapp_automation
from app.services.crypto import encrypt_str
from app.services.passwords import hash_password
from app.services.sessions import COOKIE_NAME, make_session_cookie

TEST_SECRET = "test-app-secret"
PNID = "123456789012345"
WABA = "987654321098765"
WA_ID = "4917012345678"


@pytest.fixture(autouse=True)
def _whatsapp_settings(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", TEST_SECRET)
    monkeypatch.setattr(settings, "whatsapp_verify_token", "test-verify-token")
    yield


@pytest.fixture()
def sent_calls(monkeypatch):
    calls = []

    def fake_send_text(phone_number_id, token, to_wa_id, body):
        calls.append({"pnid": phone_number_id, "to": to_wa_id, "body": body})
        return f"wamid.auto{len(calls)}"

    monkeypatch.setattr(whatsapp_api, "send_text", fake_send_text)
    return calls


@pytest.fixture()
def alerts(monkeypatch):
    calls = []

    def fake_alert(db, account, wa_id, reason, customer_text):
        calls.append({"wa_id": wa_id, "reason": reason, "text": customer_text})
        return True

    monkeypatch.setattr(whatsapp_automation, "send_handoff_alert", fake_alert)
    return calls


@pytest.fixture()
def ai_calls(monkeypatch):
    calls = {"prompts": [], "reply": "The K400 is a wireless presenter."}

    def fake_complete(messages, max_tokens=800, temperature=0.7, db=None):
        calls["prompts"].append(messages)
        return calls["reply"]

    monkeypatch.setattr(ai_chain, "complete", fake_complete)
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


def _enable(db, **overrides):
    values = {
        "enabled": True,
        "welcome_enabled": False,
        "welcome_text": "Welcome to GNKER!",
        "ai_enabled": False,
        "ai_daily_cap": 5,
        "handoff_keywords": whatsapp_automation.DEFAULT_HANDOFF_KEYWORDS,
        "kb_text": "",
        # Burst-merge is covered in test_zapflow_borrow; these
        # tests assert the immediate-reply path.
        "burst_wait_seconds": 0,
    }
    values.update(overrides)
    whatsapp_automation.save_automation_settings(db, **values)


def _inbound_payload(body="Hello, I am interested in K400", wamid="wamid.001"):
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
                            "contacts": [
                                {"profile": {"name": "Hans"}, "wa_id": WA_ID}
                            ],
                            "messages": [
                                {
                                    "from": WA_ID,
                                    "id": wamid,
                                    "timestamp": str(
                                        int(datetime.utcnow().timestamp())
                                    ),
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


def _outgoing(db):
    return (
        db.query(WhatsappMessage)
        .filter(WhatsappMessage.direction == MessageDirection.OUTGOING)
        .order_by(WhatsappMessage.id)
        .all()
    )


def _conversation(db):
    return db.query(WhatsappConversation).first()


# ---- Default OFF ----

def test_master_off_by_default_no_sends(client, sent_calls, alerts, ai_calls):
    db = SessionLocal()
    _make_account(db)
    db.close()
    resp = _post_webhook(client, _inbound_payload())
    assert resp.status_code == 200
    assert sent_calls == []
    assert alerts == []
    assert ai_calls["prompts"] == []
    db = SessionLocal()
    assert _outgoing(db) == []
    assert _conversation(db).status == "pending"
    db.close()


def test_subswitches_on_but_master_off_still_no_sends(
    client, sent_calls, ai_calls
):
    db = SessionLocal()
    _make_account(db)
    _enable(db, enabled=False, welcome_enabled=True, ai_enabled=True)
    db.close()
    _post_webhook(client, _inbound_payload())
    assert sent_calls == []
    assert ai_calls["prompts"] == []


# ---- Welcome once ----

def test_welcome_sent_once_on_first_inbound(client, sent_calls):
    db = SessionLocal()
    _make_account(db)
    _enable(db, welcome_enabled=True)
    db.close()
    _post_webhook(client, _inbound_payload(wamid="wamid.001"))
    _post_webhook(
        client, _inbound_payload(body="Any news?", wamid="wamid.002")
    )
    assert len(sent_calls) == 1
    assert sent_calls[0]["body"] == "Welcome to GNKER!"
    db = SessionLocal()
    rows = _outgoing(db)
    assert len(rows) == 1
    assert rows[0].template_name == "auto:welcome"
    assert rows[0].category == "service"
    # The second inbound reopens the conversation as pending (no
    # auto-reply answered it) — welcome does not fire twice.
    assert _conversation(db).status == "pending"
    assert whatsapp_automation.today_counts(db)["welcome"] == 1
    db.close()


# ---- Keyword rules ----

def test_keyword_rule_reply_and_exact_match(client, sent_calls):
    db = SessionLocal()
    _make_account(db)
    _enable(db)
    whatsapp_automation.add_rule(
        db, "catalogue", "contains", "Here is our catalogue link."
    )
    whatsapp_automation.add_rule(db, "MOQ", "exact", "MOQ starts from 10 units.")
    db.close()
    _post_webhook(
        client, _inbound_payload(body="Please send your catalogue", wamid="wamid.1")
    )
    _post_webhook(client, _inbound_payload(body="MOQ", wamid="wamid.2"))
    _post_webhook(
        client, _inbound_payload(body="What is the MOQ?", wamid="wamid.3")
    )
    assert [c["body"] for c in sent_calls] == [
        "Here is our catalogue link.",
        "MOQ starts from 10 units.",
    ]
    db = SessionLocal()
    assert [r.template_name for r in _outgoing(db)] == [
        "auto:keyword",
        "auto:keyword",
    ]
    db.close()


def test_disabled_rule_does_not_fire(client, sent_calls):
    db = SessionLocal()
    _make_account(db)
    _enable(db)
    whatsapp_automation.add_rule(db, "catalogue", "contains", "Link.")
    whatsapp_automation.toggle_rule(db, 0)
    db.close()
    _post_webhook(client, _inbound_payload(body="catalogue please"))
    assert sent_calls == []


# ---- Handoff keywords ----

def test_handoff_keyword_blocks_ai_and_alerts(client, sent_calls, alerts, ai_calls):
    db = SessionLocal()
    _make_account(db)
    _enable(db, ai_enabled=True, welcome_enabled=True)
    db.close()
    resp = _post_webhook(
        client, _inbound_payload(body="What is the price for 500 pcs?")
    )
    assert resp.status_code == 200
    assert sent_calls == []
    assert ai_calls["prompts"] == []
    assert len(alerts) == 1
    assert "price" in alerts[0]["reason"]
    db = SessionLocal()
    conversation = _conversation(db)
    assert conversation.status == "pending"
    assert "需人工" in conversation.internal_note
    assert whatsapp_automation.today_counts(db)["handoff"] == 1
    db.close()


def test_handoff_pauses_automation_until_note_cleared(
    client, sent_calls, alerts, ai_calls
):
    db = SessionLocal()
    _make_account(db)
    _enable(db, ai_enabled=True)
    db.close()
    _post_webhook(client, _inbound_payload(body="I need a human", wamid="wamid.1"))
    _post_webhook(
        client, _inbound_payload(body="Tell me about K400", wamid="wamid.2")
    )
    assert sent_calls == []
    assert ai_calls["prompts"] == []
    assert len(alerts) == 1  # no duplicate alert while paused


def test_agent_keyword_does_not_match_management(client, sent_calls, alerts):
    db = SessionLocal()
    _make_account(db)
    _enable(db, welcome_enabled=True)
    db.close()
    _post_webhook(
        client,
        _inbound_payload(body="We do device management for schools"),
    )
    assert alerts == []
    assert len(sent_calls) == 1  # welcome instead


# ---- AI auto-reply ----

def test_ai_reply_recorded_and_prompt_has_guardrails(
    client, sent_calls, ai_calls
):
    db = SessionLocal()
    _make_account(db)
    db.add(
        Product(
            name="K400 Wireless Presenter",
            sku="K400",
            category="Remote",
            spec="Wireless presenter",
            default_price=9.99,
            certifications="CE certificate held",
        )
    )
    db.commit()
    _enable(db, ai_enabled=True)
    db.close()
    _post_webhook(client, _inbound_payload(body="Tell me about the K400"))
    assert len(sent_calls) == 1
    assert sent_calls[0]["body"] == "The K400 is a wireless presenter."
    system = ai_calls["prompts"][0][0]["content"]
    assert "NEVER quote prices" in system
    assert "NEVER claim we hold CE, FCC, or RoHS certificates" in system
    assert "partner factories in Shenzhen" in system
    assert "customer's language" in system
    assert "K400 Wireless Presenter" in system  # KB from CRM products
    assert "9.99" not in system  # prices never enter the KB
    assert "CE certificate held" not in system  # cert field excluded
    db = SessionLocal()
    rows = _outgoing(db)
    assert rows[0].template_name == "auto:ai"
    assert _conversation(db).status == "following"
    assert whatsapp_automation.today_counts(db)["ai"] == 1
    assert whatsapp_automation.conversation_auto_today(db, 1, WA_ID) == 1
    db.close()


def test_ai_handoff_marker_stripped_and_alerted(
    client, sent_calls, alerts, ai_calls
):
    ai_calls["reply"] = (
        "Anna will follow up within 1 business day.\n[[HANDOFF]]"
    )
    db = SessionLocal()
    _make_account(db)
    _enable(db, ai_enabled=True)
    db.close()
    _post_webhook(client, _inbound_payload(body="Can you do custom firmware?"))
    assert len(sent_calls) == 1
    assert "[[HANDOFF]]" not in sent_calls[0]["body"]
    assert len(alerts) == 1
    db = SessionLocal()
    assert "需人工" in _conversation(db).internal_note
    assert _conversation(db).status == "pending"
    db.close()


def test_ai_failure_hands_off_without_customer_message(
    client, sent_calls, alerts, monkeypatch
):
    def boom(messages, max_tokens=800, temperature=0.7, db=None):
        raise RuntimeError("provider down")

    monkeypatch.setattr(ai_chain, "complete", boom)
    db = SessionLocal()
    _make_account(db)
    _enable(db, ai_enabled=True)
    db.close()
    resp = _post_webhook(client, _inbound_payload(body="Tell me about K400"))
    assert resp.status_code == 200
    assert sent_calls == []
    assert len(alerts) == 1


def test_ai_daily_cap_per_conversation(client, sent_calls, alerts, ai_calls):
    db = SessionLocal()
    _make_account(db)
    _enable(db, ai_enabled=True, ai_daily_cap=2)
    db.close()
    for i in range(3):
        _post_webhook(
            client,
            _inbound_payload(body=f"Question {i} about K400", wamid=f"wamid.{i}"),
        )
    assert len(sent_calls) == 2
    assert len(ai_calls["prompts"]) == 2
    assert len(alerts) == 1  # cap reached -> handoff alert
    db = SessionLocal()
    assert "需人工" in _conversation(db).internal_note
    db.close()


# ---- Settings page / permissions ----

def test_automation_page_shows_defaults_off(client):
    resp = client.get("/whatsapp/automation")
    assert resp.status_code == 200
    assert "关闭（默认）" in resp.text
    assert "今日自动回复" in resp.text


def test_admin_can_save_settings_and_rules(client):
    resp = client.post(
        "/whatsapp/automation/settings",
        data={
            "enabled": "on",
            "welcome_enabled": "on",
            "welcome_text": "Hi from GNKER",
            "ai_daily_cap": "3",
            "handoff_keywords": "human, 人工",
            "kb_text": "Custom KB",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    resp = client.post(
        "/whatsapp/automation/rules",
        data={"keyword": "catalogue", "match": "contains", "reply": "Link."},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    db = SessionLocal()
    settings_ = whatsapp_automation.get_automation_settings(db)
    assert settings_["enabled"] is True
    assert settings_["welcome_enabled"] is True
    assert settings_["ai_enabled"] is False
    assert settings_["ai_daily_cap"] == 3
    assert settings_["kb_text"] == "Custom KB"
    assert settings_["rules"][0]["keyword"] == "catalogue"
    db.close()


def test_non_admin_cannot_change_settings(client):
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
    resp = client.get("/whatsapp/automation")
    assert resp.status_code == 200
    assert "只有管理员可以修改" in resp.text
    resp = client.post(
        "/whatsapp/automation/settings",
        data={"enabled": "on"},
        follow_redirects=False,
    )
    assert resp.status_code == 403
    resp = client.post(
        "/whatsapp/automation/rules",
        data={"keyword": "x", "match": "contains", "reply": "y"},
        follow_redirects=False,
    )
    assert resp.status_code == 403
    db = SessionLocal()
    assert whatsapp_automation.get_automation_settings(db)["enabled"] is False
    assert whatsapp_automation.get_rules(db) == []
    db.close()
