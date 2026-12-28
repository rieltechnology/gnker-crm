"""Zapflow borrow batch (2026-12-25): UTM attribution, follow-up
draft, AI burst-merge + human pause, per-conversation drafts,
off-hours rate limit, QR-channel guardrails.

Red lines unchanged: automation default OFF, broadcast cap $0
untouched, no prices/cert claims, QR channel default off with the
180/188 main numbers blacklisted and no protocol connected.
"""

import json
import time
from datetime import datetime, timedelta

import pytest

from app.database import SessionLocal
from app.models import (
    Company,
    MessageDirection,
    Person,
    WhatsappAccount,
    WhatsappConversation,
    WhatsappMessage,
)
from app.services import ai_chain, attribution, whatsapp_api
from app.services import whatsapp_automation as auto
from app.services import whatsapp_qr
from app.services.crypto import encrypt_str

WA_ID = "4917012345678"


@pytest.fixture()
def sent_calls(monkeypatch):
    calls = []

    def fake_send_text(phone_number_id, token, to_wa_id, body):
        calls.append({"to": to_wa_id, "body": body})
        return f"wamid.z{len(calls)}"

    monkeypatch.setattr(whatsapp_api, "send_text", fake_send_text)
    return calls


def _account(db):
    account = WhatsappAccount(
        name="GNKER 销售", phone_number="8618046650018",
        phone_number_id="123456789012345", waba_id="987654321098765",
        status="CONNECTED",
    )
    db.add(account)
    db.flush()
    account.credentials_encrypted = encrypt_str(
        json.dumps({"access_token": "test-token"})
    )
    db.commit()
    db.refresh(account)
    return account


def _enable(db, **overrides):
    values = {
        "enabled": True, "welcome_enabled": False, "welcome_text": "Hi",
        "ai_enabled": False, "ai_daily_cap": 5,
        "handoff_keywords": auto.DEFAULT_HANDOFF_KEYWORDS, "kb_text": "",
        "burst_wait_seconds": 0,
    }
    values.update(overrides)
    auto.save_automation_settings(db, **values)


def _inbound(db, account, body, minutes_ago=0):
    row = WhatsappMessage(
        account_id=account.id, direction=MessageDirection.INCOMING,
        wa_id=WA_ID, body_text=body, msg_type="text", status="received",
        received_at=datetime.utcnow() - timedelta(minutes=minutes_ago),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ---- 1. UTM attribution ----

def test_parse_utm_from_url_dict_and_text():
    assert attribution.parse_utm(
        "https://www.gnker.com/k400?utm_source=google&utm_medium=cpc"
        "&utm_campaign=k400-launch"
    ) == {
        "utm_source": "google", "utm_medium": "cpc",
        "utm_campaign": "k400-launch",
    }
    assert attribution.parse_utm({"utm_source": "expo"}) == {
        "utm_source": "expo"
    }
    assert attribution.parse_utm(
        "Hi, interested utm_source=linkedin&utm_campaign=distributor"
    ) == {"utm_source": "linkedin", "utm_campaign": "distributor"}
    assert attribution.parse_utm("hello", "", None) == {}


def test_stamp_is_first_touch_only(client):
    db = SessionLocal()
    company = Company(name="Acme")
    db.add(company)
    db.flush()
    person = Person(company_id=company.id, name="Hans", email="h@a.de")
    db.add(person)
    db.commit()
    assert attribution.stamp(person, {"utm_source": "google"})
    assert not attribution.stamp(person, {"utm_source": "bing"})
    assert person.utm_source == "google"
    db.close()


def test_whatsapp_prefill_utm_stamps_conversation_and_person(
    client, sent_calls
):
    from app.services.whatsapp_sync import _ingest_message

    db = SessionLocal()
    account = _account(db)
    company = Company(name="Acme")
    db.add(company)
    db.flush()
    person = Person(
        company_id=company.id, name="Hans", phone=f"+{WA_ID}"
    )
    db.add(person)
    db.commit()
    result = _ingest_message(db, account, {"contacts": []}, {
        "from": WA_ID, "id": "wamid.utm1", "type": "text",
        "timestamp": str(int(datetime.utcnow().timestamp())),
        "text": {"body": "Hi K400 utm_source=google&utm_campaign=launch"},
    })
    assert result == "stored"
    conv = db.query(WhatsappConversation).first()
    assert conv.utm_source == "google"
    assert conv.utm_campaign == "launch"
    db.refresh(person)
    assert person.utm_source == "google"
    db.close()


# ---- 2 + 4. Follow-up draft + per-conversation draft keys ----

def test_composer_draft_keys_and_followup_button(client):
    import pathlib

    root = pathlib.Path(__file__).parent.parent / "app" / "templates"
    wa = (root / "whatsapp/_console_chat.html").read_text()
    assert 'data-draft="whatsapp:{{ account.id }}:{{ wa_id }}"' in wa
    assert 'data-followup-draft="whatsapp"' in wa
    ms = (root / "messenger/_console_chat.html").read_text()
    assert 'data-draft="messenger:{{ account.id }}:{{ psid }}"' in ms
    assert 'data-followup-draft="messenger"' in ms
    wc = (root / "web_chat/_console_chat.html").read_text()
    assert 'data-draft="webchat:{{ conv.id }}"' in wc
    assert 'data-followup-draft="web_chat"' in wc
    js = (
        pathlib.Path(__file__).parent.parent
        / "app/static/js/functional.js"
    ).read_text()
    # Fills the box only; sending stays a human click.
    assert "data-followup-draft" in js
    assert "确认后再发送" in js


# ---- 3. Burst merge + human pause ----

def test_burst_messages_merge_into_one_ai_reply(
    client, sent_calls, monkeypatch
):
    prompts = []
    monkeypatch.setattr(
        ai_chain, "complete",
        lambda messages, **kw: prompts.append(messages) or "Merged reply",
    )
    db = SessionLocal()
    account = _account(db)
    _enable(db, ai_enabled=True, burst_wait_seconds=1)
    first = _inbound(db, account, "Hello")
    assert auto.handle_inbound(db, account, first) == "queued"
    second = _inbound(db, account, "K400 quantity 100")
    assert auto.handle_inbound(db, account, second) == "queued"
    db.close()
    time.sleep(1.6)
    assert len(sent_calls) == 1
    assert sent_calls[0]["body"] == "Merged reply"
    # The single AI call saw both burst messages in history.
    history = [m["content"] for m in prompts[0]]
    assert "Hello" in history and "K400 quantity 100" in history


def test_human_reply_pauses_ai(client, sent_calls, monkeypatch):
    monkeypatch.setattr(
        ai_chain, "complete", lambda messages, **kw: "AI reply"
    )
    db = SessionLocal()
    account = _account(db)
    _enable(db, ai_enabled=True, human_pause_hours=12)
    auto.pause_ai_for_human(db, account.id, WA_ID)
    conv = db.query(WhatsappConversation).first()
    assert conv.ai_paused_until > datetime.utcnow() + timedelta(hours=11)
    msg = _inbound(db, account, "Any update?")
    assert auto.handle_inbound(db, account, msg) == "paused"
    assert sent_calls == []
    db.close()


# ---- 5. Off-hours rate limit ----

def test_offhours_reply_rate_limited_per_contact(client, sent_calls):
    db = SessionLocal()
    account = _account(db)
    # Work hours 00:00-01:00 Shanghai => almost always off-hours;
    # pin by choosing a range that excludes the current hour.
    from datetime import timezone

    hour = (
        datetime.utcnow().replace(tzinfo=timezone.utc)
        .astimezone(timezone(timedelta(hours=8))).hour
    )
    _enable(
        db, offhours_enabled=True,
        work_start_hour=(hour + 2) % 24,
        work_end_hour=(hour + 3) % 24 or 24,
        offhours_interval_minutes=60,
        offhours_text="We are offline, back in 1 business day.",
    )
    msg = _inbound(db, account, "Hello?")
    assert auto.handle_inbound(db, account, msg) == "offhours"
    assert len(sent_calls) == 1
    msg2 = _inbound(db, account, "Hello again?")
    assert auto.handle_inbound(db, account, msg2) == "offhours"
    assert len(sent_calls) == 1  # rate-limited, no second send
    db.close()


def test_automation_defaults_still_off(client):
    db = SessionLocal()
    settings_ = auto.get_automation_settings(db)
    assert settings_["enabled"] is False
    assert settings_["ai_enabled"] is False
    assert settings_["offhours_enabled"] is False
    assert settings_["burst_wait_seconds"] == 8
    assert settings_["human_pause_hours"] == 12
    db.close()


# ---- QR channel guardrails ----

def test_qr_channel_default_off_and_blacklist(client):
    db = SessionLocal()
    settings_ = whatsapp_qr.get_qr_channel_settings(db)
    assert settings_["enabled"] is False
    assert settings_["connected"] is False
    # Main numbers rejected in every format.
    for raw in ("8618046650018", "+86 180 4665 0018", "008618823763418"):
        error = whatsapp_qr.enable_qr_channel(
            db, phone=raw, risk_confirmed=True
        )
        assert "黑名单" in error
    # No risk confirmation, no enable.
    error = whatsapp_qr.enable_qr_channel(
        db, phone="85291234567", risk_confirmed=False
    )
    assert "风险确认" in error
    assert whatsapp_qr.get_qr_channel_settings(db)["enabled"] is False
    # Disposable number + confirmation enables the entry only.
    assert whatsapp_qr.enable_qr_channel(
        db, phone="+852 9123 4567", risk_confirmed=True
    ) == ""
    settings_ = whatsapp_qr.get_qr_channel_settings(db)
    assert settings_["enabled"] is True
    assert settings_["phone"] == "85291234567"
    assert settings_["connected"] is False
    whatsapp_qr.disable_qr_channel(db)
    assert whatsapp_qr.get_qr_channel_settings(db)["enabled"] is False
    db.close()


def test_qr_channel_page_shows_warning(client):
    # 2026-12-28: QR channel fully separated from the official
    # channel — own page /whatsapp-qr; the old nested path only
    # 303-redirects there.
    resp = client.get("/whatsapp/qr-channel", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/whatsapp-qr"
    resp = client.get("/whatsapp-qr")
    assert resp.status_code == 200
    assert "非官方协议" in resp.text
    assert "一次性小号" in resp.text
    assert "180" in resp.text and "188" in resp.text
    assert "网关未部署" in resp.text
    # Blacklisted number via the form is rejected with the warning.
    resp = client.post(
        "/whatsapp-qr/enable",
        data={"phone": "8618046650018", "risk_confirmed": "on"},
    )
    assert "黑名单" in resp.text
