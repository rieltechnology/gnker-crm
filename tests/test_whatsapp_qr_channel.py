"""WhatsApp QR channel (Baileys gateway) — separation + guardrails.

The QR channel is completely separate from the official Cloud API
channel: own page /whatsapp-qr, own tables whatsapp_qr_*, own
gateway. These tests pin: default OFF, blacklist on enable and on
the gateway-bound number, no send while disabled, events secret,
inbound landing only in QR tables, daily send cap, old-path
redirect, independent nav item, no QR entry on official accounts.
"""

import pytest

from app.database import SessionLocal
from app.models import WhatsappConversation, WhatsappMessage
from app.models.whatsapp_qr import (
    DIRECTION_OUTGOING,
    WhatsappQrConversation,
    WhatsappQrMessage,
)
from app.routers import whatsapp_qr as qr_router
from app.services import whatsapp_qr

SMALL = "85291234567"
PEER = "85298765432"
SECRET = "test-gateway-secret"


@pytest.fixture(autouse=True)
def _gateway_env(monkeypatch):
    # Default: gateway not deployed. Tests opt in explicitly.
    monkeypatch.delenv("WHATSAPP_QR_GATEWAY_URL", raising=False)
    monkeypatch.delenv("WHATSAPP_QR_GATEWAY_SECRET", raising=False)


def _enable(client, phone=SMALL):
    return client.post(
        "/whatsapp-qr/enable",
        data={"phone": phone, "risk_confirmed": "on"},
    )


def _counts():
    db = SessionLocal()
    try:
        return (
            db.query(WhatsappQrConversation).count(),
            db.query(WhatsappQrMessage).count(),
            db.query(WhatsappConversation).count(),
            db.query(WhatsappMessage).count(),
        )
    finally:
        db.close()


def test_default_off_and_gateway_not_deployed_honest(client):
    db = SessionLocal()
    assert whatsapp_qr.get_qr_channel_settings(db)["enabled"] is False
    db.close()
    resp = client.get("/whatsapp-qr")
    assert resp.status_code == 200
    assert "还没有小号" in resp.text
    assert "网关未部署" in resp.text
    assert "非官方协议" in resp.text
    assert "一次性小号" in resp.text


def test_blacklist_enable_rejected(client):
    for raw in ("8618046650018", "+86 188 2376 3418"):
        resp = _enable(client, phone=raw)
        assert "黑名单" in resp.text
    db = SessionLocal()
    assert whatsapp_qr.get_qr_channel_settings(db)["enabled"] is False
    db.close()


def test_enable_requires_risk_confirmation(client):
    resp = client.post("/whatsapp-qr/enable", data={"phone": SMALL})
    assert "风险确认" in resp.text
    db = SessionLocal()
    assert whatsapp_qr.get_qr_channel_settings(db)["enabled"] is False
    db.close()


def test_send_rejected_when_not_enabled(client, monkeypatch):
    called = []
    monkeypatch.setattr(
        qr_router.gateway, "send_text",
        lambda to, text, account_id=None: called.append((to, text)) or (True, {}),
    )
    resp = client.post(
        "/whatsapp-qr/send", data={"to": PEER, "text": "hi"}
    )
    assert "未启用" in resp.text
    assert called == []
    assert _counts() == (0, 0, 0, 0)


def test_connect_rejected_when_not_enabled(client, monkeypatch):
    called = []
    monkeypatch.setattr(
        qr_router.gateway, "connect",
        lambda account_id=None: called.append(account_id) or (True, {}),
    )
    resp = client.post("/whatsapp-qr/connect")
    assert "未启用" in resp.text
    assert called == []


def test_events_secret_unconfigured_and_wrong_rejected(client, monkeypatch):
    payload = {
        "type": "message", "peer_phone": PEER, "text": "hello",
        "provider_id": "m1",
    }
    # No secret configured in env: reject everything.
    resp = client.post(
        "/api/whatsapp-qr/events", json=payload,
        headers={"X-Gateway-Secret": SECRET},
    )
    assert resp.status_code == 401
    # Configured but wrong header: reject.
    monkeypatch.setenv("WHATSAPP_QR_GATEWAY_SECRET", SECRET)
    resp = client.post(
        "/api/whatsapp-qr/events", json=payload,
        headers={"X-Gateway-Secret": "wrong"},
    )
    assert resp.status_code == 401
    assert _counts() == (0, 0, 0, 0)


def test_inbound_lands_in_qr_tables_only(client, monkeypatch):
    _enable(client)
    monkeypatch.setenv("WHATSAPP_QR_GATEWAY_SECRET", SECRET)
    resp = client.post(
        "/api/whatsapp-qr/events",
        json={
            "type": "message", "direction": "incoming",
            "me_phone": SMALL, "peer_phone": PEER,
            "peer_name": "Peer", "text": "你好，想问价格",
            "provider_id": "baileys-1",
        },
        headers={"X-Gateway-Secret": SECRET},
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    # QR tables got it; official tables untouched.
    assert _counts() == (1, 1, 0, 0)
    db = SessionLocal()
    conv = db.query(WhatsappQrConversation).one()
    assert conv.peer_phone == PEER and conv.unread == 1
    msg = db.query(WhatsappQrMessage).one()
    assert msg.body_text == "你好，想问价格"
    db.close()
    # Redelivery with same provider_id is deduped.
    resp = client.post(
        "/api/whatsapp-qr/events",
        json={
            "type": "message", "peer_phone": PEER, "text": "你好，想问价格",
            "provider_id": "baileys-1",
        },
        headers={"X-Gateway-Secret": SECRET},
    )
    assert resp.json().get("dropped") == "duplicate"
    assert _counts() == (1, 1, 0, 0)


def test_inbound_blacklisted_peer_dropped(client, monkeypatch):
    _enable(client)
    monkeypatch.setenv("WHATSAPP_QR_GATEWAY_SECRET", SECRET)
    resp = client.post(
        "/api/whatsapp-qr/events",
        json={
            "type": "message", "peer_phone": "8618046650018",
            "text": "hi", "provider_id": "baileys-2",
        },
        headers={"X-Gateway-Secret": SECRET},
    )
    assert resp.json().get("dropped") == "blacklisted_peer"
    assert _counts() == (0, 0, 0, 0)


def test_blacklisted_bound_number_auto_logout_and_disable(
    client, monkeypatch
):
    _enable(client)
    monkeypatch.setenv("WHATSAPP_QR_GATEWAY_SECRET", SECRET)
    logouts = []
    monkeypatch.setattr(
        qr_router.gateway, "logout",
        lambda account_id=None: logouts.append(account_id) or (True, {}),
    )
    resp = client.post(
        "/api/whatsapp-qr/events",
        json={
            "type": "connection", "state": "connected",
            "me_phone": "8618823763418", "me_name": "GNKER",
        },
        headers={"X-Gateway-Secret": SECRET},
    )
    assert resp.json().get("action") == "logout_blacklisted_me"
    assert logouts == [1]  # account id 1 session logged out
    db = SessionLocal()
    settings_ = whatsapp_qr.get_qr_channel_settings(db)
    assert settings_["enabled"] is False
    assert "公司主号" in settings_["last_error"]
    db.close()


def test_blacklisted_bound_number_seen_on_page_auto_disconnects(
    client, monkeypatch
):
    _enable(client)
    logouts = []
    monkeypatch.setattr(
        qr_router.gateway, "logout",
        lambda account_id=None: logouts.append(account_id) or (True, {}),
    )
    monkeypatch.setattr(
        qr_router.gateway, "fetch_statuses",
        lambda: {
            "configured": True, "error": "",
            "sessions": {"1": {
                "configured": True, "state": "connected",
                "qr_png_data_url": None,
                "me_phone": "8618046650018", "me_name": "GNKER",
                "error": "",
            }},
        },
    )
    resp = client.get("/whatsapp-qr")
    assert resp.status_code == 200
    assert "公司主号" in resp.text
    assert logouts == [1]  # account id 1 session logged out
    db = SessionLocal()
    assert whatsapp_qr.get_qr_channel_settings(db)["enabled"] is False
    db.close()


def test_send_records_and_daily_limit(client, monkeypatch):
    _enable(client)
    monkeypatch.setattr(
        qr_router.gateway, "send_text",
        lambda to, text, account_id=None: (True, {"provider_id": "out-1"}),
    )
    resp = client.post(
        "/whatsapp-qr/send", data={"to": PEER, "text": "您好"}
    )
    assert "已发送" in resp.text
    assert _counts() == (1, 1, 0, 0)
    # Fill the rest of today's cap directly in the QR table.
    db = SessionLocal()
    conv = db.query(WhatsappQrConversation).one()
    for i in range(whatsapp_qr.DAILY_SEND_LIMIT - 1):
        db.add(WhatsappQrMessage(
            conversation_id=conv.id, direction=DIRECTION_OUTGOING,
            body_text="x", provider_id=f"fill-{i}", status="sent",
        ))
    db.commit()
    assert whatsapp_qr.count_sent_today(db) == whatsapp_qr.DAILY_SEND_LIMIT
    db.close()
    called = []
    monkeypatch.setattr(
        qr_router.gateway, "send_text",
        lambda to, text, account_id=None: called.append(1) or (True, {}),
    )
    resp = client.post(
        "/whatsapp-qr/send", data={"to": PEER, "text": "再来一条"}
    )
    assert "每日上限" in resp.text
    assert "防封" in resp.text
    assert called == []


def test_send_to_blacklisted_peer_rejected(client, monkeypatch):
    _enable(client)
    called = []
    monkeypatch.setattr(
        qr_router.gateway, "send_text",
        lambda to, text, account_id=None: called.append(1) or (True, {}),
    )
    resp = client.post(
        "/whatsapp-qr/send",
        data={"to": "8618046650018", "text": "hi"},
    )
    assert "黑名单" in resp.text
    assert called == []


def test_old_path_redirects_and_nav_separated(client):
    resp = client.get("/whatsapp/qr-channel", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/whatsapp-qr"
    resp = client.post(
        "/whatsapp/qr-channel/enable",
        data={"phone": SMALL, "risk_confirmed": "on"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/whatsapp-qr"
    # Independent nav item next to official WhatsApp.
    resp = client.get("/whatsapp-qr")
    assert 'href="/whatsapp-qr"' in resp.text
    assert "WhatsApp扫码·小号" in resp.text
    assert 'href="/whatsapp"' in resp.text
    # Official accounts page no longer carries the QR entry.
    resp = client.get("/whatsapp/accounts")
    assert resp.status_code == 200
    assert "qr-channel" not in resp.text
    assert "扫码通道" not in resp.text


def test_qr_page_shows_qr_image_when_gateway_waiting_scan(
    client, monkeypatch
):
    _enable(client)
    monkeypatch.setattr(
        qr_router.gateway, "fetch_statuses",
        lambda: {
            "configured": True, "error": "",
            "sessions": {"1": {
                "configured": True, "state": "qr",
                "qr_png_data_url": "data:image/png;base64,iVBORw0KGgo=",
                "me_phone": None, "me_name": None, "error": "",
            }},
        },
    )
    resp = client.get("/whatsapp-qr")
    assert resp.status_code == 200
    assert "等待扫码" in resp.text
    assert "data:image/png;base64,iVBORw0KGgo=" in resp.text
