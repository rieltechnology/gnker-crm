"""WhatsApp QR channel — multiple small numbers.

Each account: own switch, gateway session, conversations and
daily send cap. Company numbers 180/188 blacklisted per account;
bound-number mismatch rejected per account; deleting/disabling
one account never touches the others.
"""

import pytest

from app.database import SessionLocal
from app.models.whatsapp_qr import (
    DIRECTION_OUTGOING,
    WhatsappQrAccount,
    WhatsappQrConversation,
    WhatsappQrMessage,
)
from app.routers import whatsapp_qr as qr_router
from app.services import whatsapp_qr

SMALL_A = "85291234567"
SMALL_B = "85297654321"
PEER = "85298765432"
SECRET = "test-gateway-secret"


@pytest.fixture(autouse=True)
def _gateway_env(monkeypatch):
    monkeypatch.delenv("WHATSAPP_QR_GATEWAY_URL", raising=False)
    monkeypatch.delenv("WHATSAPP_QR_GATEWAY_SECRET", raising=False)


def _add(client, label, phone):
    return client.post(
        "/whatsapp-qr/accounts",
        data={"label": label, "phone": phone, "risk_confirmed": "on"},
    )


def _accounts():
    db = SessionLocal()
    try:
        return [
            (a.id, a.label, a.phone, a.enabled)
            for a in whatsapp_qr.list_accounts(db)
        ]
    finally:
        db.close()


def _event(client, monkeypatch, payload):
    monkeypatch.setenv("WHATSAPP_QR_GATEWAY_SECRET", SECRET)
    return client.post(
        "/api/whatsapp-qr/events", json=payload,
        headers={"X-Gateway-Secret": SECRET},
    )


def test_add_two_accounts_and_switch_view(client):
    assert "已添加" in _add(client, "小号A", SMALL_A).text
    assert "已添加" in _add(client, "小号B", SMALL_B).text
    rows = _accounts()
    assert [r[1] for r in rows] == ["小号A", "小号B"]
    assert all(r[3] for r in rows)
    page_a = client.get(f"/whatsapp-qr?a={rows[0][0]}")
    assert "当前小号：小号A" in page_a.text
    assert "小号B" in page_a.text  # account card list shows both
    page_b = client.get(f"/whatsapp-qr?a={rows[1][0]}")
    assert "当前小号：小号B" in page_b.text


def test_add_duplicate_and_blacklisted_rejected_per_account(client):
    _add(client, "小号A", SMALL_A)
    assert "已经添加过" in _add(client, "重复", SMALL_A).text
    for raw in ("8618046650018", "+86 188 2376 3418"):
        assert "黑名单" in _add(client, "主号", raw).text
    # No risk confirmation, no account.
    resp = client.post(
        "/whatsapp-qr/accounts",
        data={"label": "无确认", "phone": SMALL_B},
    )
    assert "风险确认" in resp.text
    assert len(_accounts()) == 1


def test_max_accounts_cap(client):
    db = SessionLocal()
    for i in range(whatsapp_qr.MAX_ACCOUNTS):
        account, error = whatsapp_qr.create_account(
            db, label=f"号{i}", phone=f"852900000{i:02d}",
            risk_confirmed=True,
        )
        assert error == "" and account is not None
    account, error = whatsapp_qr.create_account(
        db, label="超额", phone="85291111111", risk_confirmed=True,
    )
    assert account is None and "上限" in error
    db.close()


def test_inbound_isolated_per_account_same_peer(client, monkeypatch):
    _add(client, "小号A", SMALL_A)
    _add(client, "小号B", SMALL_B)
    a_id, b_id = _accounts()[0][0], _accounts()[1][0]
    for account_id, me, text in (
        (a_id, SMALL_A, "给A的消息"),
        (b_id, SMALL_B, "给B的消息"),
    ):
        resp = _event(client, monkeypatch, {
            "type": "message", "direction": "incoming",
            "account_id": account_id, "me_phone": me,
            "peer_phone": PEER, "text": text,
            "provider_id": "same-provider-id",
        })
        assert resp.json()["ok"] is True
    db = SessionLocal()
    convs = db.query(WhatsappQrConversation).all()
    # Same peer + same provider id, two isolated conversations.
    assert len(convs) == 2
    assert {c.account_id for c in convs} == {a_id, b_id}
    assert db.query(WhatsappQrMessage).count() == 2
    db.close()
    page_a = client.get(f"/whatsapp-qr?a={a_id}")
    assert "给A的消息" in page_a.text
    assert "给B的消息" not in page_a.text
    page_b = client.get(f"/whatsapp-qr?a={b_id}")
    assert "给B的消息" in page_b.text
    assert "给A的消息" not in page_b.text


def test_disable_and_delete_one_account_keeps_other(
    client, monkeypatch
):
    _add(client, "小号A", SMALL_A)
    _add(client, "小号B", SMALL_B)
    a_id, b_id = _accounts()[0][0], _accounts()[1][0]
    for account_id, me in ((a_id, SMALL_A), (b_id, SMALL_B)):
        _event(client, monkeypatch, {
            "type": "message", "account_id": account_id,
            "me_phone": me, "peer_phone": PEER, "text": "hi",
            "provider_id": f"m-{account_id}",
        })
    logouts = []
    monkeypatch.setattr(
        qr_router.gateway, "logout",
        lambda account_id=None: logouts.append(account_id) or (True, {}),
    )
    resp = client.post(f"/whatsapp-qr/accounts/{a_id}/disable")
    assert "已停用" in resp.text
    rows = {r[0]: r for r in _accounts()}
    assert rows[a_id][3] is False and rows[b_id][3] is True
    # Inbound to the disabled account is dropped, B still lands.
    resp = _event(client, monkeypatch, {
        "type": "message", "account_id": a_id, "me_phone": SMALL_A,
        "peer_phone": PEER, "text": "不该进来", "provider_id": "m-x",
    })
    assert resp.json().get("dropped") == "channel_disabled"
    resp = client.post(f"/whatsapp-qr/accounts/{a_id}/delete")
    assert "已删除" in resp.text
    assert [r[0] for r in _accounts()] == [b_id]
    db = SessionLocal()
    convs = db.query(WhatsappQrConversation).all()
    assert len(convs) == 1 and convs[0].account_id == b_id
    assert db.query(WhatsappQrMessage).count() == 1
    db.close()
    assert logouts == [a_id, a_id]


def test_enable_requires_risk_confirmation(client):
    _add(client, "小号A", SMALL_A)
    a_id = _accounts()[0][0]
    client.post(f"/whatsapp-qr/accounts/{a_id}/disable")
    resp = client.post(f"/whatsapp-qr/accounts/{a_id}/enable", data={})
    assert "风险确认" in resp.text
    assert _accounts()[0][3] is False
    resp = client.post(
        f"/whatsapp-qr/accounts/{a_id}/enable",
        data={"risk_confirmed": "on"},
    )
    assert "已启用" in resp.text
    assert _accounts()[0][3] is True


def test_daily_limit_independent_per_account(client, monkeypatch):
    _add(client, "小号A", SMALL_A)
    _add(client, "小号B", SMALL_B)
    a_id, b_id = _accounts()[0][0], _accounts()[1][0]
    sent = []
    monkeypatch.setattr(
        qr_router.gateway, "send_text",
        lambda to, text, account_id=None: sent.append(account_id)
        or (True, {"provider_id": f"out-{len(sent)}"}),
    )
    db = SessionLocal()
    account_a = db.get(WhatsappQrAccount, a_id)
    conv = WhatsappQrConversation(
        site_id=1, account_id=a_id, peer_phone=PEER,
    )
    db.add(conv)
    db.flush()
    for i in range(whatsapp_qr.DAILY_SEND_LIMIT):
        db.add(WhatsappQrMessage(
            conversation_id=conv.id, direction=DIRECTION_OUTGOING,
            body_text="x", provider_id=f"fill-{i}", status="sent",
        ))
    db.commit()
    assert whatsapp_qr.count_sent_today(db, a_id) == 30
    assert whatsapp_qr.count_sent_today(db, b_id) == 0
    db.close()
    resp = client.post("/whatsapp-qr/send", data={
        "account_id": a_id, "to": PEER, "text": "超额",
    })
    assert "每号每日上限" in resp.text
    assert sent == []
    # B is unaffected by A's cap and sends from B's session.
    resp = client.post("/whatsapp-qr/send", data={
        "account_id": b_id, "to": PEER, "text": "B发一条",
    })
    assert "已发送" in resp.text
    assert sent == [b_id]


def test_blacklisted_bound_number_disables_only_that_account(
    client, monkeypatch
):
    _add(client, "小号A", SMALL_A)
    _add(client, "小号B", SMALL_B)
    a_id, b_id = _accounts()[0][0], _accounts()[1][0]
    logouts = []
    monkeypatch.setattr(
        qr_router.gateway, "logout",
        lambda account_id=None: logouts.append(account_id) or (True, {}),
    )
    resp = _event(client, monkeypatch, {
        "type": "connection", "state": "connected",
        "account_id": a_id, "me_phone": "8618046650018",
    })
    assert resp.json().get("action") == "logout_blacklisted_me"
    rows = {r[0]: r for r in _accounts()}
    assert rows[a_id][3] is False and rows[b_id][3] is True
    assert logouts == [a_id]


def test_mismatched_bound_number_rejected(client, monkeypatch):
    _add(client, "小号A", SMALL_A)
    a_id = _accounts()[0][0]
    logouts = []
    monkeypatch.setattr(
        qr_router.gateway, "logout",
        lambda account_id=None: logouts.append(account_id) or (True, {}),
    )
    # Scanned a different (non-blacklisted) number into A's slot.
    resp = _event(client, monkeypatch, {
        "type": "connection", "state": "connected",
        "account_id": a_id, "me_phone": SMALL_B,
    })
    assert resp.json().get("action") == "logout_mismatched_me"
    assert _accounts()[0][3] is False
    assert logouts == [a_id]
    db = SessionLocal()
    assert "不一致" in db.get(WhatsappQrAccount, a_id).last_error
    db.close()


def test_connect_uses_own_session(client, monkeypatch):
    _add(client, "小号A", SMALL_A)
    _add(client, "小号B", SMALL_B)
    b_id = _accounts()[1][0]
    connects = []
    monkeypatch.setattr(
        qr_router.gateway, "connect",
        lambda account_id=None: connects.append(account_id) or (True, {}),
    )
    monkeypatch.setattr(
        qr_router.gateway, "fetch_status",
        lambda account_id=None: {
            "configured": True, "state": "qr",
            "qr_png_data_url": None, "me_phone": None,
            "me_name": None, "error": "",
        },
    )
    resp = client.post(f"/whatsapp-qr/accounts/{b_id}/connect")
    assert "小号B" in resp.text
    assert connects == [b_id]
