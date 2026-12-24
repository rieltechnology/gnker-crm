"""Website live chat: public API, AI reply + handoff, inbox, migration."""

import pytest
from sqlalchemy import inspect

from app.database import SessionLocal, engine
from app.models.web_chat import (
    SENDER_AGENT,
    SENDER_AI,
    SENDER_VISITOR,
    WebChatConversation,
    WebChatMessage,
)
from app.services import web_chat as chat_service


@pytest.fixture(autouse=True)
def _clean_chat_state(monkeypatch):
    chat_service.reset_rate_limits()
    alerts = []
    monkeypatch.setattr(
        chat_service,
        "send_alert",
        lambda db, conv, subject: alerts.append(subject) or True,
    )
    yield alerts
    chat_service.reset_rate_limits()


def _mock_ai(monkeypatch, reply="MOQ starts from 10 units per model."):
    calls = []

    def fake_complete(messages, max_tokens=800, temperature=0.7, db=None):
        calls.append(messages)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("app.services.ai_chain.complete", fake_complete)
    return calls


def _create(client, **extra):
    payload = {"page": "https://www.gnker.com/products/", "language": "en-US"}
    payload.update(extra)
    resp = client.post("/api/web-chat/conversations", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _send(client, token, body):
    return client.post(
        f"/api/web-chat/conversations/{token}/messages", json={"body": body}
    )


# ------------------------------------------------------------------
# Public API
# ------------------------------------------------------------------


def test_create_and_resume_conversation(client):
    data = _create(client)
    token = data["conversation"]["token"]
    assert token and data["resumed"] is False
    again = _create(client, token=token)
    assert again["resumed"] is True
    assert again["conversation"]["token"] == token
    db = SessionLocal()
    conv = db.query(WebChatConversation).one()
    assert conv.source_page == "https://www.gnker.com/products/"
    assert conv.language == "en-US"
    # Only a hash of the IP is stored, never the raw address.
    assert len(conv.ip_hash) == 64 and "127.0.0.1" not in conv.ip_hash
    db.close()


def test_send_message_gets_ai_reply(client, monkeypatch):
    calls = _mock_ai(monkeypatch)
    token = _create(client)["conversation"]["token"]
    resp = _send(client, token, "What is your MOQ?")
    assert resp.status_code == 200, resp.text
    messages = resp.json()["messages"]
    assert [m["sender"] for m in messages] == [SENDER_VISITOR, SENDER_AI]
    assert "10 units" in messages[1]["body"]
    # Guardrail prompt is the system message and carries the hard rules.
    system = calls[0][0]
    assert system["role"] == "system"
    for needle in (
        "MOQ starts from 10 units",
        "NEVER quote prices",
        "NEVER claim we hold CE, FCC, or RoHS",
        "partner factories in Shenzhen",
        "NEVER say we own our own factory",
        "+86 188 2376 3418",
        chat_service.HANDOFF_MARKER,
    ):
        assert needle in system["content"], needle
    assert "18046650018" not in system["content"]


def test_poll_returns_new_messages(client, monkeypatch):
    _mock_ai(monkeypatch)
    token = _create(client)["conversation"]["token"]
    sent = _send(client, token, "Hello").json()["messages"]
    last_id = sent[-1]["id"]
    resp = client.get(
        f"/api/web-chat/conversations/{token}/messages",
        params={"after_id": last_id},
    )
    assert resp.status_code == 200
    assert resp.json()["messages"] == []
    # Agent reply shows up on the next poll.
    db = SessionLocal()
    conv = db.query(WebChatConversation).one()
    chat_service.add_message(db, conv, SENDER_AGENT, "Hi, this is Anna.")
    db.commit()
    db.close()
    resp = client.get(
        f"/api/web-chat/conversations/{token}/messages",
        params={"after_id": last_id},
    )
    messages = resp.json()["messages"]
    assert len(messages) == 1 and messages[0]["sender"] == SENDER_AGENT


def test_unknown_token_404(client):
    assert _send(client, "nope", "hi").status_code == 404
    resp = client.get("/api/web-chat/conversations/nope/messages")
    assert resp.status_code == 404


def test_message_validation_and_honeypot(client, monkeypatch):
    _mock_ai(monkeypatch)
    token = _create(client)["conversation"]["token"]
    assert _send(client, token, "   ").status_code == 422
    assert _send(client, token, "x" * 2001).status_code == 422
    resp = client.post(
        f"/api/web-chat/conversations/{token}/messages",
        json={"body": "spam", "website": "http://spam.example"},
    )
    assert resp.status_code == 200 and resp.json()["messages"] == []
    db = SessionLocal()
    assert db.query(WebChatMessage).count() == 0
    db.close()


def test_rate_limit_send(client, monkeypatch):
    _mock_ai(monkeypatch)
    monkeypatch.setattr("app.routers.web_chat.LIMIT_SEND_CONV", (60, 2))
    token = _create(client)["conversation"]["token"]
    assert _send(client, token, "one").status_code == 200
    assert _send(client, token, "two").status_code == 200
    assert _send(client, token, "three").status_code == 429


def test_rate_limit_create(client, monkeypatch):
    monkeypatch.setattr("app.routers.web_chat.LIMIT_CREATE", (600, 2))
    _create(client)
    _create(client)
    resp = client.post("/api/web-chat/conversations", json={})
    assert resp.status_code == 429


def test_cors_allows_gnker_origin_only(client):
    resp = client.options(
        "/api/web-chat/conversations",
        headers={
            "Origin": "https://www.gnker.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert resp.headers.get("access-control-allow-origin") == (
        "https://www.gnker.com"
    )
    resp = client.post(
        "/api/web-chat/conversations",
        json={},
        headers={"Origin": "https://evil.example"},
    )
    assert resp.status_code == 403
    assert "access-control-allow-origin" not in resp.headers


def test_submit_email(client, _clean_chat_state):
    token = _create(client)["conversation"]["token"]
    resp = client.post(
        f"/api/web-chat/conversations/{token}/email",
        json={"email": "not-an-email"},
    )
    assert resp.status_code == 422
    resp = client.post(
        f"/api/web-chat/conversations/{token}/email",
        json={"email": "buyer@company.com"},
    )
    assert resp.status_code == 200
    assert resp.json()["conversation"]["has_email"] is True
    db = SessionLocal()
    assert db.query(WebChatConversation).one().visitor_email == (
        "buyer@company.com"
    )
    db.close()
    assert any("邮箱" in s for s in _clean_chat_state)


def test_first_message_alerts(client, monkeypatch, _clean_chat_state):
    _mock_ai(monkeypatch)
    token = _create(client)["conversation"]["token"]
    _send(client, token, "Hello")
    _send(client, token, "Anyone there?")
    assert _clean_chat_state.count("网站有新的聊天咨询") == 1


# ------------------------------------------------------------------
# AI handoff / failure / agent takeover
# ------------------------------------------------------------------


def test_ai_handoff_marker(client, monkeypatch, _clean_chat_state):
    _mock_ai(
        monkeypatch,
        reply=(
            "Thanks — Anna will prepare your quotation and follow up "
            "within 1 business day. Please leave your email here.\n"
            + chat_service.HANDOFF_MARKER
        ),
    )
    token = _create(client)["conversation"]["token"]
    resp = _send(client, token, "Quote for 500 pcs K500 to Germany")
    body = resp.json()["messages"][1]["body"]
    assert chat_service.HANDOFF_MARKER not in body
    assert resp.json()["conversation"]["needs_human"] is True
    assert any("转人工" in s for s in _clean_chat_state)
    # After handoff the AI no longer auto-replies.
    resp = _send(client, token, "Also need packaging")
    assert [m["sender"] for m in resp.json()["messages"]] == [SENDER_VISITOR]


def test_ai_failure_fallback(client, monkeypatch):
    _mock_ai(monkeypatch, reply=RuntimeError("provider down"))
    token = _create(client)["conversation"]["token"]
    resp = _send(client, token, "Hello?")
    assert resp.status_code == 200
    ai_msg = resp.json()["messages"][1]
    assert ai_msg["sender"] == SENDER_AI
    assert "1 business day" in ai_msg["body"]
    assert "+86 188 2376 3418" in ai_msg["body"]
    assert resp.json()["conversation"]["needs_human"] is True


def test_agent_reply_stops_ai(client, monkeypatch):
    calls = _mock_ai(monkeypatch)
    token = _create(client)["conversation"]["token"]
    _send(client, token, "What is your MOQ?")
    db = SessionLocal()
    conv_id = db.query(WebChatConversation).one().id
    db.close()
    resp = client.post(
        f"/web-chat/{conv_id}/reply", data={"body": "Hi, Anna here."}
    )
    assert resp.status_code == 200
    resp = _send(client, token, "Thanks!")
    assert [m["sender"] for m in resp.json()["messages"]] == [SENDER_VISITOR]
    # AI only answered the first message (inbox detail may also call
    # the translator for the Chinese reading view — not counted).
    chat_calls = [
        c for c in calls if "chat assistant" in c[0]["content"]
    ]
    assert len(chat_calls) == 1


# ------------------------------------------------------------------
# Workbench inbox
# ------------------------------------------------------------------


def test_inbox_list_and_detail_render(client, monkeypatch):
    _mock_ai(monkeypatch)
    token = _create(client)["conversation"]["token"]
    _send(client, token, "Do you ship to Brazil?")
    resp = client.get("/web-chat")
    assert resp.status_code == 200
    assert "网站聊天" in resp.text
    # List preview shows the latest message (the AI reply here).
    assert "MOQ starts from 10 units" in resp.text
    assert "console-unread" in resp.text  # unread badge in console list
    assert "打开 gnker.com 官网" in resp.text
    db = SessionLocal()
    conv_id = db.query(WebChatConversation).one().id
    db.close()
    resp = client.get(f"/web-chat/{conv_id}")
    assert resp.status_code == 200
    assert "Do you ship to Brazil?" in resp.text
    assert ">AI</span>" in resp.text  # AI badge in console thread
    # Viewing the thread marks visitor messages read.
    db = SessionLocal()
    assert chat_service.unread_visitor_count(db) == 0
    db.close()


def test_close_conversation(client, monkeypatch):
    _mock_ai(monkeypatch)
    token = _create(client)["conversation"]["token"]
    _send(client, token, "Hello")
    db = SessionLocal()
    conv_id = db.query(WebChatConversation).one().id
    db.close()
    resp = client.post(f"/web-chat/{conv_id}/close")
    assert resp.status_code == 200
    assert _send(client, token, "still there?").status_code == 409


def test_widget_static_file(client):
    resp = client.get("/static/js/web-chat-widget.js")
    assert resp.status_code == 200
    assert "gnker-chat-btn" in resp.text
    assert "Hi, welcome to GNKER. How can we help you today?" in resp.text
    assert "18046650018" not in resp.text


# ------------------------------------------------------------------
# Migration
# ------------------------------------------------------------------


def test_migration_web_chat_round_trip(tmp_path, monkeypatch):
    """Upgrade to head, single head, downgrade drops the chat tables,
    upgrade restores them — on a throwaway SQLite file."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine

    db_url = f"sqlite:///{tmp_path}/webchat-mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["e5f6a7b8c902"]  # quote requests migration
    command.upgrade(cfg, "head")
    tables = inspect(create_engine(db_url)).get_table_names()
    assert "web_chat_conversations" in tables
    assert "web_chat_messages" in tables
    command.downgrade(cfg, "b8e4f2a6c913")
    tables = inspect(create_engine(db_url)).get_table_names()
    assert "web_chat_conversations" not in tables
    assert "web_chat_messages" not in tables
    command.upgrade(cfg, "head")
    tables = inspect(create_engine(db_url)).get_table_names()
    assert "web_chat_conversations" in tables
