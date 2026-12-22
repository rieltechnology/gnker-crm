"""Web-chat three-pane console + email-customer features."""

from datetime import datetime, timedelta

import pytest

from app.database import SessionLocal
from app.models import Company, Person
from app.models.tag import CustomerTag
from app.models.web_chat import WebChatConversation, WebChatMessage
from app.services import web_chat as chat


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    chat.reset_rate_limits()
    monkeypatch.setattr(chat, "send_alert", lambda db, conv, s: True)
    monkeypatch.setattr(
        "app.services.ai_chain.complete",
        lambda messages, max_tokens=800, temperature=0.7, db=None: (
            "Thanks! MOQ starts from 10 units."
        ),
    )
    yield
    chat.reset_rate_limits()


def _conv(client, email="", body=""):
    resp = client.post(
        "/api/web-chat/conversations",
        json={"page": "https://www.gnker.com/k400/", "language": "en-US"},
    )
    token = resp.json()["conversation"]["token"]
    if body:
        client.post(
            f"/api/web-chat/conversations/{token}/messages",
            json={"body": body},
        )
    if email:
        client.post(
            f"/api/web-chat/conversations/{token}/email",
            json={"email": email},
        )
    db = SessionLocal()
    conv = db.query(WebChatConversation).order_by(
        WebChatConversation.id.desc()
    ).first()
    cid = conv.id
    db.close()
    return token, cid


def test_console_tabs_search_and_rail(client):
    _conv(client, email="buyer@acme.de", body="MOQ for K400, 500 pcs?")
    resp = client.get("/web-chat")
    assert resp.status_code == 200
    for label in ("全部", "待回复", "跟进中", "已完结", "只看我的"):
        assert label in resp.text
    assert "高意向" in resp.text
    db = SessionLocal()
    cid = db.query(WebChatConversation).one().id
    db.close()
    resp = client.get(f"/web-chat/{cid}")
    assert resp.status_code == 200
    assert "客户阶段" in resp.text  # shared profile rail
    assert "会话管理" in resp.text
    assert "AI 起草回复" in resp.text
    resp = client.get("/web-chat?q=acme")
    assert "buyer@acme.de" in resp.text or "buyer" in resp.text
    resp = client.get("/web-chat?status=done")
    assert "这个筛选下还没有对话" in resp.text


def test_identity_merge_creates_then_matches(client):
    _conv(client, email="new@shop.example", body="hello")
    db = SessionLocal()
    conv = db.query(WebChatConversation).one()
    assert conv.person_id and conv.company_id
    person = db.get(Person, conv.person_id)
    assert person.email == "new@shop.example"
    assert db.get(Company, conv.company_id).source == "网站聊天"
    db.close()
    # Second conversation, same email: matched, not duplicated.
    _conv(client, email="new@shop.example", body="again")
    db = SessionLocal()
    assert db.query(Person).count() == 1
    assert db.query(Company).count() == 1
    db.close()


def test_high_intent_tag_and_today_card(client):
    _conv(client, email="hot@acme.de", body="What is your price for 1000 units?")
    db = SessionLocal()
    conv = db.query(WebChatConversation).one()
    assert conv.high_intent is True
    assert conv.mgmt_status == "pending"
    tags = db.query(CustomerTag).filter(CustomerTag.name == "高意向").all()
    assert len(tags) == 1
    assert chat.high_intent_pending_count(db) == 1
    db.close()
    resp = client.get("/today")
    assert "高意向待回复" in resp.text
    # No email -> never graded.
    _conv(client, body="price please")
    db = SessionLocal()
    convs = db.query(WebChatConversation).all()
    assert [c.high_intent for c in convs].count(True) == 1
    db.close()


def test_management_status_assign_note_link(client):
    _conv(client, body="hi")
    db = SessionLocal()
    cid = db.query(WebChatConversation).one().id
    from app.models import User

    uid = db.query(User).first().id
    company = Company(name="Link Co", source="test")
    db.add(company)
    db.flush()
    person = Person(company_id=company.id, name="Lena", email="lena@link.example")
    db.add(person)
    db.commit()
    pid = person.id
    db.close()
    assert client.post(f"/web-chat/{cid}/status", data={"status": "bogus"}).status_code == 400
    client.post(f"/web-chat/{cid}/assign", data={"assigned_user_id": str(uid)})
    client.post(f"/web-chat/{cid}/note", data={"internal_note": "跟进中备注"})
    client.post(f"/web-chat/{cid}/link", data={"person_id": str(pid)})
    resp = client.get("/web-chat?mine=1")
    assert "Lena" in resp.text
    client.post(f"/web-chat/{cid}/status", data={"status": "done"})
    db = SessionLocal()
    conv = db.get(WebChatConversation, cid)
    assert conv.mgmt_status == "done" and conv.status == "closed"
    assert conv.internal_note == "跟进中备注"
    db.close()


def test_offline_email_cap_optout_and_unsubscribe(client, monkeypatch):
    _conv(client, email="off@acme.de", body="hello")
    db = SessionLocal()
    conv = db.query(WebChatConversation).one()
    conv.last_visitor_at = datetime.utcnow() - timedelta(hours=2)
    db.commit()
    sent = []
    monkeypatch.setattr(
        "app.services.mail_send.default_from_account", lambda db: object()
    )
    monkeypatch.setattr(
        "app.services.mail_send.send_mail",
        lambda db, acct, to, cc, subject, body, track=True: sent.append(
            (to, subject, body)
        ),
    )
    for _ in range(4):
        result = chat.maybe_email_offline_reply(db, conv, "Our reply")
    assert result == "cap"
    assert len(sent) == 3
    assert f"[WC-{conv.id}]" in sent[0][1]
    assert "Unsubscribe" in sent[0][2]
    cid = conv.id
    db.close()
    # Unsubscribe link works without login and stops further mail.
    sig = chat.unsubscribe_token(cid)
    resp = client.get(f"/web-chat/unsubscribe?id={cid}&sig={sig}")
    assert resp.status_code == 200
    assert client.get(f"/web-chat/unsubscribe?id={cid}&sig=bad").status_code == 400
    db = SessionLocal()
    conv = db.get(WebChatConversation, cid)
    assert conv.email_opt_out is True
    assert chat.maybe_email_offline_reply(db, conv, "x") == "opted-out"
    db.close()


def test_agent_reply_emails_offline_visitor(client, monkeypatch):
    _conv(client, email="gone@acme.de", body="MOQ?")
    db = SessionLocal()
    conv = db.query(WebChatConversation).one()
    conv.last_visitor_at = datetime.utcnow() - timedelta(hours=1)
    db.commit()
    cid = conv.id
    db.close()
    sent = []
    monkeypatch.setattr(
        "app.services.mail_send.default_from_account", lambda db: object()
    )
    monkeypatch.setattr(
        "app.services.mail_send.send_mail",
        lambda db, acct, to, cc, subject, body, track=True: sent.append(subject),
    )
    resp = client.post(
        f"/web-chat/{cid}/reply",
        data={"body": "MOQ starts from 10 units.", "auto_translate": ""},
        follow_redirects=False,
    )
    assert "offline-emailed" in resp.headers["location"]
    assert len(sent) == 1
    db = SessionLocal()
    conv = db.get(WebChatConversation, cid)
    assert conv.mgmt_status == "following"
    db.close()


def test_email_reply_threads_back_and_reopens(client):
    _conv(client, email="back@acme.de", body="hi")
    db = SessionLocal()
    conv = db.query(WebChatConversation).one()
    chat.close_conversation(db, conv)
    db.commit()
    assert chat.ingest_email_reply(
        db, f"Re: Your GNKER chat [WC-{conv.id}]", "Thanks, 500 pcs please"
    )
    db.commit()
    db.refresh(conv)
    assert conv.status == "open" and conv.mgmt_status == "pending"
    last = (
        db.query(WebChatMessage)
        .filter(WebChatMessage.conversation_id == conv.id)
        .order_by(WebChatMessage.id.desc())
        .first()
    )
    assert last.sender == "visitor" and "500 pcs" in last.body
    assert not chat.ingest_email_reply(db, "no token", "x")
    db.close()


def test_summary_draft_then_staff_confirmed_send(client, monkeypatch):
    _conv(client, email="sum@acme.de", body="K400 500 pcs OEM logo?")
    db = SessionLocal()
    cid = db.query(WebChatConversation).one().id
    db.close()
    resp = client.post(f"/web-chat/{cid}/summary-draft")
    assert resp.status_code == 200
    assert "确认发送" in resp.text
    sent = []
    monkeypatch.setattr(
        "app.services.mail_send.default_from_account", lambda db: object()
    )
    monkeypatch.setattr(
        "app.services.mail_send.send_mail",
        lambda db, acct, to, cc, subject, body, track=True: sent.append(
            (to, subject)
        ),
    )
    resp = client.post(
        f"/web-chat/{cid}/summary-send",
        data={"body": "Summary body confirmed by staff."},
        follow_redirects=False,
    )
    assert "summary-sent" in resp.headers["location"]
    assert sent and sent[0][0] == ["sum@acme.de"]
    db = SessionLocal()
    assert db.get(WebChatConversation, cid).summary_sent_at is not None
    db.close()


def test_ai_draft_endpoint_guardrails(client, monkeypatch):
    _conv(client, body="price for K400?")
    db = SessionLocal()
    cid = db.query(WebChatConversation).one().id
    db.close()
    captured = {}

    def fake_complete(messages, max_tokens=800, temperature=0.7, db=None):
        captured["system"] = messages[0]["content"]
        return "Please share quantity and market for a quotation."

    monkeypatch.setattr("app.services.ai_chain.complete", fake_complete)
    monkeypatch.setattr("app.services.ai_chain.is_configured", lambda: True)
    resp = client.post(
        "/api/ai/webchat-reply", json={"conversation_id": cid}
    )
    assert resp.status_code == 200
    assert "quotation" in resp.json()["draft"]
    assert "Never quote prices" in captured["system"]
    assert "partner factories" in captured["system"]
