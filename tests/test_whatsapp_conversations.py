"""WhatsApp conversation management (batch 1): assignment, status,
internal note, pending queue.

Covers the management row lifecycle (get_or_create idempotence,
inbound reopens, outbound reply moves pending -> following), the
three POST endpoints, list filtering, and the migration backfill.
"""

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database import SessionLocal
from app.models import (
    MessageDirection,
    User,
    UserRole,
    WhatsappAccount,
    WhatsappConversation,
    WhatsappMessage,
)
from app.services import whatsapp_api
from app.services.crypto import encrypt_str
from app.services.passwords import hash_password
from app.services.whatsapp_sync import (
    get_or_create_conversation,
    list_conversations,
    touch_conversation_inbound,
    touch_conversation_outbound,
)

TEST_SECRET = "test-app-secret"
PNID = "123456789012345"
WABA = "987654321098765"
WA_ID = "8613800000000"


@pytest.fixture(autouse=True)
def _whatsapp_settings(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", TEST_SECRET)
    monkeypatch.setattr(settings, "whatsapp_verify_token", "test-verify-token")
    yield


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


def _make_user(db, email="member@example.com", display_name="小王", is_active=True):
    user = User(
        email=email,
        password_hash=hash_password("member-password"),
        display_name=display_name,
        role=UserRole.MEMBER,
        is_active=is_active,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _inbound_payload(wamid="wamid.001", ts=None):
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
                                {"profile": {"name": "张三"}, "wa_id": WA_ID}
                            ],
                            "messages": [
                                {
                                    "from": WA_ID,
                                    "id": wamid,
                                    "timestamp": str(
                                        int(ts or datetime.utcnow().timestamp())
                                    ),
                                    "type": "text",
                                    "text": {"body": "你好，我想咨询 K400"},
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


def _conversation(db, account_id=1, wa_id=WA_ID):
    return (
        db.query(WhatsappConversation)
        .filter(
            WhatsappConversation.account_id == account_id,
            WhatsappConversation.wa_id == wa_id,
        )
        .first()
    )


# ---- get_or_create / unique ----

def test_get_or_create_is_idempotent(client):
    db = SessionLocal()
    account = _make_account(db)
    first = get_or_create_conversation(db, account.id, WA_ID)
    second = get_or_create_conversation(db, account.id, WA_ID)
    assert first.id == second.id
    assert db.query(WhatsappConversation).count() == 1
    assert first.status == "pending"
    assert first.assigned_user_id is None
    assert first.internal_note == ""
    db.close()


def test_conversation_unique_constraint(client):
    db = SessionLocal()
    account = _make_account(db)
    get_or_create_conversation(db, account.id, WA_ID)
    db.add(WhatsappConversation(account_id=account.id, wa_id=WA_ID))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.close()


# ---- Automatic status transitions ----

def test_inbound_webhook_creates_pending_conversation(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    resp = _post_webhook(client, _inbound_payload())
    assert resp.status_code == 200
    db = SessionLocal()
    conv = _conversation(db)
    assert conv is not None
    assert conv.status == "pending"
    assert conv.last_inbound_at is not None
    db.close()


def test_inbound_reopens_done_and_duplicate_does_not(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    _post_webhook(client, _inbound_payload(wamid="wamid.001"))
    db = SessionLocal()
    conv = _conversation(db)
    conv.status = "done"
    db.add(conv)
    db.commit()
    db.close()
    # Redelivery of the same wamid: duplicate, must not reopen.
    _post_webhook(client, _inbound_payload(wamid="wamid.001"))
    db = SessionLocal()
    assert _conversation(db).status == "done"
    db.close()
    # A genuinely new customer message reopens.
    _post_webhook(client, _inbound_payload(wamid="wamid.002"))
    db = SessionLocal()
    assert _conversation(db).status == "pending"
    assert db.query(WhatsappConversation).count() == 1
    db.close()


def test_outbound_touch_pending_to_following_done_stays(client):
    db = SessionLocal()
    account = _make_account(db)
    conv = touch_conversation_inbound(db, account.id, WA_ID)
    assert conv.status == "pending"
    conv = touch_conversation_outbound(db, account.id, WA_ID)
    assert conv.status == "following"
    assert conv.last_outbound_at is not None
    conv.status = "done"
    db.add(conv)
    db.commit()
    conv = touch_conversation_outbound(db, account.id, WA_ID)
    assert conv.status == "done"
    db.close()


def test_send_reply_moves_pending_to_following(client, monkeypatch):
    db = SessionLocal()
    account = _make_account(db)
    db.add(
        WhatsappMessage(
            account_id=account.id,
            provider_id="wamid.in1",
            direction=MessageDirection.INCOMING,
            wa_id=WA_ID,
            customer_name="张三",
            body_text="你好",
            msg_type="text",
            status="received",
            received_at=datetime.utcnow() - timedelta(minutes=30),
        )
    )
    db.commit()
    touch_conversation_inbound(db, account.id, WA_ID)
    db.close()
    monkeypatch.setattr(
        whatsapp_api, "send_text", lambda pnid, token, to, body: "wamid.sent1"
    )
    resp = client.post(
        f"/whatsapp/1/{WA_ID}/send",
        data={"kind": "text", "body": "您好，K400 有现货"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    db = SessionLocal()
    conv = _conversation(db)
    assert conv.status == "following"
    assert conv.last_outbound_at is not None
    db.close()


def test_detail_page_creates_conversation(client):
    db = SessionLocal()
    _make_account(db)
    db.close()
    resp = client.get(f"/whatsapp/1/{WA_ID}")
    assert resp.status_code == 200
    assert "会话管理" in resp.text
    db = SessionLocal()
    assert _conversation(db) is not None
    db.close()


# ---- POST endpoints ----

def test_assign_status_note_endpoints(client):
    db = SessionLocal()
    _make_account(db)
    member = _make_user(db)
    db.close()

    resp = client.post(
        f"/whatsapp/1/{WA_ID}/assign",
        data={"assigned_user_id": str(member.id)},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    resp = client.post(
        f"/whatsapp/1/{WA_ID}/status",
        data={"status": "done"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    resp = client.post(
        f"/whatsapp/1/{WA_ID}/note",
        data={"internal_note": "已报价，等客户确认数量"},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    db = SessionLocal()
    conv = _conversation(db)
    assert conv.assigned_user_id == member.id
    assert conv.status == "done"
    assert conv.internal_note == "已报价，等客户确认数量"
    db.close()

    # Unassign with empty value.
    resp = client.post(
        f"/whatsapp/1/{WA_ID}/assign",
        data={"assigned_user_id": ""},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    db = SessionLocal()
    assert _conversation(db).assigned_user_id is None
    db.close()


def test_management_endpoints_reject_invalid_values(client):
    db = SessionLocal()
    _make_account(db)
    inactive = _make_user(
        db, email="gone@example.com", display_name="已停用", is_active=False
    )
    db.close()

    resp = client.post(
        f"/whatsapp/1/{WA_ID}/status",
        data={"status": "bogus"},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    resp = client.post(
        f"/whatsapp/1/{WA_ID}/assign",
        data={"assigned_user_id": "99999"},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    resp = client.post(
        f"/whatsapp/1/{WA_ID}/assign",
        data={"assigned_user_id": str(inactive.id)},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    resp = client.post(
        f"/whatsapp/1/{WA_ID}/assign",
        data={"assigned_user_id": "not-a-number"},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    resp = client.post(
        f"/whatsapp/99999/{WA_ID}/status",
        data={"status": "done"},
        follow_redirects=False,
    )
    assert resp.status_code == 404


def test_management_endpoints_require_login(client):
    from fastapi.testclient import TestClient

    from app.main import app

    bare = TestClient(app, raise_server_exceptions=False)
    for path, data in (
        (f"/whatsapp/1/{WA_ID}/assign", {"assigned_user_id": ""}),
        (f"/whatsapp/1/{WA_ID}/status", {"status": "done"}),
        (f"/whatsapp/1/{WA_ID}/note", {"internal_note": "x"}),
    ):
        resp = bare.post(path, data=data, follow_redirects=False)
        assert resp.status_code == 303, path
        assert resp.headers["location"].startswith("/login"), path


# ---- List filtering / waiting ----

def _seed_two_conversations(db):
    account = _make_account(db)
    member = _make_user(db)
    now = datetime.utcnow()
    for wa_id, name, hours_ago in (
        (WA_ID, "张三", 6),          # pending, overdue (> 4h)
        ("8613900000000", "李四", 1),  # following, assigned to member
    ):
        db.add(
            WhatsappMessage(
                account_id=account.id,
                provider_id=f"wamid.{wa_id}",
                direction=MessageDirection.INCOMING,
                wa_id=wa_id,
                customer_name=name,
                body_text="你好",
                msg_type="text",
                status="received",
                is_read=False,
                received_at=now - timedelta(hours=hours_ago),
            )
        )
    db.commit()
    touch_conversation_inbound(
        db, account.id, WA_ID, now - timedelta(hours=6)
    )
    conv2 = touch_conversation_inbound(
        db, account.id, "8613900000000", now - timedelta(hours=1)
    )
    conv2.status = "following"
    conv2.assigned_user_id = member.id
    conv2.internal_note = "重点客户"
    db.add(conv2)
    db.commit()
    return account, member


def test_list_conversations_filters_and_waiting(client):
    db = SessionLocal()
    account, member = _seed_two_conversations(db)

    entries = list_conversations(db, account.id)
    assert len(entries) == 2
    by_wa = {e["wa_id"]: e for e in entries}
    assert by_wa[WA_ID]["status"] == "pending"
    assert by_wa[WA_ID]["waiting_overdue"] is True
    assert by_wa[WA_ID]["waiting_label"] == "已等 6 小时"
    assert by_wa[WA_ID]["unread"] == 1
    assert by_wa[WA_ID]["assigned_user"] is None
    assert by_wa["8613900000000"]["status"] == "following"
    assert by_wa["8613900000000"]["assigned_user"].id == member.id
    assert by_wa["8613900000000"]["has_note"] is True
    assert by_wa["8613900000000"]["waiting_label"] == ""

    pending = list_conversations(db, account.id, status="pending")
    assert [e["wa_id"] for e in pending] == [WA_ID]
    mine = list_conversations(db, account.id, assigned_user_id=member.id)
    assert [e["wa_id"] for e in mine] == ["8613900000000"]
    db.close()


def test_list_page_filter_tabs(client):
    db = SessionLocal()
    _seed_two_conversations(db)
    db.close()

    resp = client.get("/whatsapp")
    assert resp.status_code == 200
    assert "待回复 (1)" in resp.text
    assert "跟进中 (1)" in resp.text
    assert "未指派" in resp.text
    assert "小王" in resp.text
    assert "已等 6 小时" in resp.text

    resp = client.get("/whatsapp?status=pending")
    assert WA_ID in resp.text
    assert "8613900000000" not in resp.text

    resp = client.get("/whatsapp?status=following")
    assert "8613900000000" in resp.text
    assert WA_ID not in resp.text

    # The logged-in admin has nothing assigned.
    resp = client.get("/whatsapp?mine=1")
    assert WA_ID not in resp.text
    assert "8613900000000" not in resp.text


# ---- Migration backfill ----

def test_migration_backfill_and_downgrade(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect, text

    db_file = tmp_path / "mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))

    command.upgrade(cfg, "e1f2a3b4c5d6")
    engine = create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO whatsapp_accounts "
                "(id, name, phone_number, phone_number_id, created_at) "
                "VALUES (1, 'GNKER', '8618046650018', 'pnid1', "
                "'2026-12-01 00:00:00')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO whatsapp_messages "
                "(account_id, provider_id, direction, wa_id, body_text, "
                "msg_type, status, is_read, received_at, created_at) VALUES "
                "(1, 'wamid.a', 'incoming', '8613800000000', 'hi', 'text', "
                "'received', 0, '2026-12-20 10:00:00', '2026-12-20 10:00:00'), "
                "(1, 'wamid.b', 'outgoing', '8613800000000', 'hello', 'text', "
                "'sent', 1, NULL, '2026-12-20 11:00:00'), "
                "(1, 'wamid.c', 'incoming', '8613900000000', 'yo', 'text', "
                "'received', 0, '2026-12-20 12:00:00', '2026-12-20 12:00:00')"
            )
        )
    engine.dispose()

    command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db_file}")
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT wa_id, status, assigned_user_id, internal_note, "
                "last_inbound_at, last_outbound_at "
                "FROM whatsapp_conversations ORDER BY wa_id"
            )
        ).fetchall()
    assert len(rows) == 2
    first, second = rows
    assert first[0] == "8613800000000"
    assert first[1] == "pending"
    assert first[2] is None
    assert first[3] == ""
    assert str(first[4]).startswith("2026-12-20 10:00:00")
    assert str(first[5]).startswith("2026-12-20 11:00:00")
    assert second[0] == "8613900000000"
    assert str(second[4]).startswith("2026-12-20 12:00:00")
    assert second[5] is None
    engine.dispose()

    command.downgrade(cfg, "e1f2a3b4c5d6")
    engine = create_engine(f"sqlite:///{db_file}")
    assert "whatsapp_conversations" not in inspect(engine).get_table_names()
    engine.dispose()

    command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db_file}")
    assert "whatsapp_conversations" in inspect(engine).get_table_names()
    engine.dispose()
