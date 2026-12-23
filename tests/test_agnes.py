"""Agnes AI tests: service client + draft endpoints + UI wiring.

The live Agnes API is never called: service tests monkeypatch
``httpx.post``; endpoint and draft-builder tests monkeypatch
``ai_chain.complete`` (drafting runs through the AI chain now).
"""

import uuid

import httpx
import pytest

from app.config import settings
from app.database import SessionLocal
from app.models import (
    MailAccount,
    MailProvider,
    Message,
    MessageDirection,
    Person,
    Product,
    WhatsappAccount,
    WhatsappMessage,
)
from app.services import agnes, ai_chain


# ---- Helpers ----

@pytest.fixture(autouse=True)
def _agnes_key(monkeypatch):
    """Most tests run with a (fake) key configured."""
    monkeypatch.setattr(settings, "agnes_api_key", "test-key")
    monkeypatch.setattr(settings, "agnes_api_base", "https://apihub.agnes-ai.com/v1")
    monkeypatch.setattr(settings, "agnes_model", "agnes-3.0-flash")
    yield


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


def _fake_post_ok(capture):
    def fake(url, headers=None, json=None, timeout=None):
        capture["url"] = url
        capture["headers"] = headers or {}
        capture["json"] = json or {}
        return _FakeResp(
            200,
            {"choices": [{"message": {"content": "CANNED DRAFT"}}]},
        )

    return fake


def _make_account(db, email="sales@example.com"):
    account = MailAccount(
        name="Sales", provider=MailProvider.IMAP_SMTP, email=email, can_send=True
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return account


def _make_message(db, account, sender="alice@example.com", subject="K400 order",
                  body="Hello, please send the quotation.", thread_id="t1",
                  direction=MessageDirection.INCOMING):
    msg = Message(
        account_id=account.id,
        provider_id=f"p-{uuid.uuid4().hex[:12]}",
        direction=direction,
        subject=subject,
        sender=sender,
        recipients="sales@example.com",
        body_text=body,
        folder="INBOX",
        thread_id=thread_id,
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return msg


def _make_product(db, name="K400", sku="K400", category="Remote",
                  spec="Wireless presenter, 100m range", notes=""):
    p = Product(name=name, sku=sku, category=category, spec=spec, notes=notes)
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def _make_wa_account(db):
    account = WhatsappAccount(
        name="GNKER 销售",
        phone_number="8618046650018",
        phone_number_id="123456789012345",
        waba_id="987654321098765",
        display_name="GNKER",
        status="CONNECTED",
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return account


def _make_wa_message(db, account, wa_id="8613800000000", direction=MessageDirection.INCOMING,
                     body="Hello, I want a K400 quote.", customer_name="Alice"):
    m = WhatsappMessage(
        account_id=account.id,
        provider_id=f"wamid-{uuid.uuid4().hex[:12]}",
        direction=direction,
        wa_id=wa_id,
        customer_name=customer_name,
        body_text=body,
        msg_type="text",
    )
    db.add(m)
    db.commit()
    db.refresh(m)
    return m


def _fake_complete(capture):
    def fake(messages, max_tokens=800, temperature=0.7):
        capture["messages"] = messages
        capture["max_tokens"] = max_tokens
        return "CANNED DRAFT"

    return fake


# ---- Service: complete() ----

def test_complete_posts_to_agnes_with_auth(monkeypatch):
    capture = {}
    monkeypatch.setattr(httpx, "post", _fake_post_ok(capture))
    text = agnes.complete([{"role": "user", "content": "hi"}])
    assert text == "CANNED DRAFT"
    assert capture["url"] == "https://apihub.agnes-ai.com/v1/chat/completions"
    assert capture["headers"]["Authorization"] == "Bearer test-key"
    assert capture["json"]["model"] == "agnes-3.0-flash"
    assert capture["json"]["messages"] == [{"role": "user", "content": "hi"}]


def test_complete_no_key_raises(monkeypatch):
    monkeypatch.setattr(settings, "agnes_api_key", "")
    with pytest.raises(agnes.AgnesError) as ei:
        agnes.complete([{"role": "user", "content": "hi"}])
    assert "AGNES_API_KEY" in str(ei.value)


def test_complete_http_error_raises_with_status(monkeypatch):
    def fake(url, headers=None, json=None, timeout=None):
        return _FakeResp(401, {"error": {"message": "bad key"}})

    monkeypatch.setattr(httpx, "post", fake)
    with pytest.raises(agnes.AgnesError) as ei:
        agnes.complete([{"role": "user", "content": "hi"}])
    assert "401" in str(ei.value)
    assert "bad key" in str(ei.value)
    assert "test-key" not in str(ei.value)


def test_complete_network_error_raises(monkeypatch):
    def fake(url, headers=None, json=None, timeout=None):
        raise httpx.ConnectError("boom", request=None)

    monkeypatch.setattr(httpx, "post", fake)
    with pytest.raises(agnes.AgnesError):
        agnes.complete([{"role": "user", "content": "hi"}])


def test_complete_empty_content_raises(monkeypatch):
    def fake(url, headers=None, json=None, timeout=None):
        return _FakeResp(200, {"choices": [{"message": {"content": "  "}}]})

    monkeypatch.setattr(httpx, "post", fake)
    with pytest.raises(agnes.AgnesError):
        agnes.complete([{"role": "user", "content": "hi"}])


def test_complete_malformed_response_raises(monkeypatch):
    def fake(url, headers=None, json=None, timeout=None):
        return _FakeResp(200, {"nope": True})

    monkeypatch.setattr(httpx, "post", fake)
    with pytest.raises(agnes.AgnesError):
        agnes.complete([{"role": "user", "content": "hi"}])


def test_is_configured(monkeypatch):
    assert agnes.is_configured() is True
    monkeypatch.setattr(settings, "agnes_api_key", "")
    assert agnes.is_configured() is False
    monkeypatch.setattr(settings, "agnes_api_key", "   ")
    assert agnes.is_configured() is False


# ---- Service: draft prompt builders ----

def test_draft_mail_reply_uses_thread(monkeypatch):
    capture = {}
    monkeypatch.setattr(ai_chain, "complete", _fake_complete(capture))
    text = ai_chain.draft_mail_reply([
        {"sender": "alice@example.com", "subject": "K400 order", "body": "Please send the quotation."},
        {"sender": "sales@example.com", "subject": "Re: K400 order", "body": "Here is the quote."},
    ])
    assert text == "CANNED DRAFT"
    user_text = capture["messages"][1]["content"]
    assert "Please send the quotation." in user_text
    assert "Here is the quote." in user_text
    # The draft is the body only: no subject, no signature.
    assert "no signature" in user_text


def test_draft_mail_reply_empty_thread_raises(monkeypatch):
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    with pytest.raises(ai_chain.AIChainError):
        ai_chain.draft_mail_reply([{"sender": "a", "subject": "", "body": "  "}])


def test_draft_product_description_full_and_line(monkeypatch):
    capture = {}
    monkeypatch.setattr(ai_chain, "complete", _fake_complete(capture))
    text = ai_chain.draft_product_description("K400", sku="K400", category="Remote",
                                           spec="100m range", style="full")
    assert text == "CANNED DRAFT"
    assert "K400" in capture["messages"][1]["content"]
    assert "100m range" in capture["messages"][1]["content"]
    text = ai_chain.draft_product_description("K400", sku="K400", style="line")
    assert text == "CANNED DRAFT"
    assert "ONE concise sentence" in capture["messages"][1]["content"]


def test_draft_product_description_needs_name(monkeypatch):
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    with pytest.raises(ai_chain.AIChainError):
        ai_chain.draft_product_description("   ")


def test_draft_whatsapp_reply_uses_conversation(monkeypatch):
    capture = {}
    monkeypatch.setattr(ai_chain, "complete", _fake_complete(capture))
    text = ai_chain.draft_whatsapp_reply([
        {"direction": "incoming", "body": "Do you have K400 in stock?"},
        {"direction": "outgoing", "body": "Yes, we do."},
    ], person_name="Alice")
    assert text == "CANNED DRAFT"
    assert "Do you have K400 in stock?" in capture["messages"][1]["content"]
    assert "Alice" in capture["messages"][1]["content"]


def test_draft_whatsapp_reply_empty_raises(monkeypatch):
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    with pytest.raises(ai_chain.AIChainError):
        ai_chain.draft_whatsapp_reply([{"direction": "incoming", "body": ""}])


def test_draft_template_wording_uses_placeholders(monkeypatch):
    capture = {}
    monkeypatch.setattr(ai_chain, "complete", _fake_complete(capture))
    text = ai_chain.draft_template_wording([
        {"direction": "incoming", "body": "Please follow up on the K400 quote."},
    ])
    assert text == "CANNED DRAFT"
    assert "{{1}}" in capture["messages"][0]["content"]
    assert "{{2}}" in capture["messages"][0]["content"]


# ---- Endpoints: mail reply ----

def test_api_mail_reply_returns_draft(client, monkeypatch):
    db = SessionLocal()
    account = _make_account(db)
    m1 = _make_message(db, account, body="Please send the K400 quotation.")
    m2 = _make_message(db, account, sender="sales@example.com",
                       subject="Re: K400 order", body="Here is the quote.",
                       direction=MessageDirection.OUTGOING)
    m1_id = m1.id
    db.close()
    capture = {}
    monkeypatch.setattr(ai_chain, "complete", _fake_complete(capture))
    r = client.post("/api/ai/mail-reply", json={"message_id": m1_id})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["draft"] == "CANNED DRAFT"
    assert data["ai"] is True
    # Both thread messages reach the prompt.
    user_text = capture["messages"][1]["content"]
    assert "Please send the K400 quotation." in user_text
    assert "Here is the quote." in user_text
    # Nothing was auto-sent: no new message row was created.
    db = SessionLocal()
    assert db.query(Message).count() == 2
    db.close()


def test_api_mail_reply_404(client, monkeypatch):
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    r = client.post("/api/ai/mail-reply", json={"message_id": 99999})
    assert r.status_code == 404


def test_api_mail_reply_not_configured_503(client, monkeypatch):
    monkeypatch.setattr(settings, "agnes_api_key", "")
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    r = client.post("/api/ai/mail-reply", json={"message_id": 1})
    assert r.status_code == 503
    assert r.json()["ok"] is False


def test_api_mail_reply_ai_error_502(client, monkeypatch):
    db = SessionLocal()
    account = _make_account(db)
    m1 = _make_message(db, account)
    db.close()

    def boom(messages, max_tokens=800, temperature=0.7):
        raise ai_chain.AIChainError("Agnes 暂时不可用")

    monkeypatch.setattr(ai_chain, "complete", boom)
    r = client.post("/api/ai/mail-reply", json={"message_id": m1.id})
    assert r.status_code == 502
    assert "Agnes 暂时不可用" in r.json()["error"]


# ---- Endpoints: product description ----

def test_api_product_description_by_id(client, monkeypatch):
    db = SessionLocal()
    p = _make_product(db)
    db.close()
    capture = {}
    monkeypatch.setattr(ai_chain, "complete", _fake_complete(capture))
    r = client.post("/api/ai/product-description", json={"product_id": p.id})
    assert r.status_code == 200
    assert r.json()["draft"] == "CANNED DRAFT"
    assert "K400" in capture["messages"][1]["content"]


def test_api_product_description_raw_fields_line_style(client, monkeypatch):
    capture = {}
    monkeypatch.setattr(ai_chain, "complete", _fake_complete(capture))
    r = client.post("/api/ai/product-description", json={
        "name": "K500", "sku": "K500", "category": "Remote", "style": "line",
    })
    assert r.status_code == 200
    assert "ONE concise sentence" in capture["messages"][1]["content"]


def test_api_product_description_404(client, monkeypatch):
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    r = client.post("/api/ai/product-description", json={"product_id": 99999})
    assert r.status_code == 404


def test_api_product_description_no_name_502(client, monkeypatch):
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    r = client.post("/api/ai/product-description", json={"name": "   "})
    assert r.status_code == 502


def test_api_product_description_not_configured_503(client, monkeypatch):
    monkeypatch.setattr(settings, "agnes_api_key", "")
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    r = client.post("/api/ai/product-description", json={"name": "K400"})
    assert r.status_code == 503


# ---- Endpoints: WhatsApp ----

def test_api_whatsapp_reply_returns_draft(client, monkeypatch):
    db = SessionLocal()
    account = _make_wa_account(db)
    _make_wa_message(db, account, body="Do you have K400 in stock?")
    _make_wa_message(db, account, direction=MessageDirection.OUTGOING,
                     body="Yes, 500 in stock.")
    account_id = account.id
    db.close()
    capture = {}
    monkeypatch.setattr(ai_chain, "complete", _fake_complete(capture))
    r = client.post("/api/ai/whatsapp-reply",
                    json={"account_id": account_id, "wa_id": "8613800000000"})
    assert r.status_code == 200
    assert r.json()["draft"] == "CANNED DRAFT"
    user_text = capture["messages"][1]["content"]
    assert "Do you have K400 in stock?" in user_text
    assert "Yes, 500 in stock." in user_text
    # Nothing was auto-sent: no new WhatsApp message row was created.
    db = SessionLocal()
    assert db.query(WhatsappMessage).count() == 2
    db.close()


def test_api_whatsapp_reply_404(client, monkeypatch):
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    r = client.post("/api/ai/whatsapp-reply", json={"account_id": 99999, "wa_id": "1"})
    assert r.status_code == 404


def test_api_whatsapp_reply_not_configured_503(client, monkeypatch):
    monkeypatch.setattr(settings, "agnes_api_key", "")
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    r = client.post("/api/ai/whatsapp-reply", json={"account_id": 1, "wa_id": "1"})
    assert r.status_code == 503


def test_api_whatsapp_reply_empty_conversation_502(client, monkeypatch):
    db = SessionLocal()
    account = _make_wa_account(db)
    db.close()
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    r = client.post("/api/ai/whatsapp-reply",
                    json={"account_id": account.id, "wa_id": "8613800000000"})
    assert r.status_code == 502


def test_api_template_wording_returns_draft(client, monkeypatch):
    db = SessionLocal()
    account = _make_wa_account(db)
    _make_wa_message(db, account, body="Please follow up on the K400 quote.")
    account_id = account.id
    db.close()
    capture = {}
    monkeypatch.setattr(ai_chain, "complete", _fake_complete(capture))
    r = client.post("/api/ai/template-wording",
                    json={"account_id": account_id, "wa_id": "8613800000000"})
    assert r.status_code == 200
    assert r.json()["draft"] == "CANNED DRAFT"
    assert "{{1}}" in capture["messages"][0]["content"]


def test_api_template_wording_not_configured_503(client, monkeypatch):
    monkeypatch.setattr(settings, "agnes_api_key", "")
    monkeypatch.setattr(ai_chain, "complete", _fake_complete({}))
    r = client.post("/api/ai/template-wording", json={"account_id": 1, "wa_id": "1"})
    assert r.status_code == 503


# ---- UI wiring: buttons present when configured, disabled when not ----

def test_mail_detail_shows_ai_button_when_configured(client):
    db = SessionLocal()
    account = _make_account(db)
    m = _make_message(db, account)
    db.close()
    r = client.get(f"/mail/{m.id}")
    assert r.status_code == 200
    assert "AI 起草回复" in r.text
    assert "mail-ai-draft-btn" in r.text  # inline reply AI draft (2026-12-23)


def test_mail_detail_ai_button_disabled_when_not_configured(client, monkeypatch):
    monkeypatch.setattr(settings, "agnes_api_key", "")
    db = SessionLocal()
    account = _make_account(db)
    m = _make_message(db, account)
    db.close()
    r = client.get(f"/mail/{m.id}")
    assert r.status_code == 200
    assert "AI 起草回复" in r.text
    assert "未配置 AI Key" in r.text


def test_product_form_shows_ai_button(client):
    r = client.get("/products/new")
    assert r.status_code == 200
    assert "AI 生成规格描述" in r.text
    assert "/api/ai/product-description" in r.text


def test_quote_form_shows_ai_button(client):
    db = SessionLocal()
    _make_product(db)
    db.close()
    r = client.get("/quotes/new")
    assert r.status_code == 200
    assert "line-ai" in r.text
    assert "/api/ai/product-description" in r.text


def test_whatsapp_detail_shows_ai_buttons(client):
    db = SessionLocal()
    account = _make_wa_account(db)
    _make_wa_message(db, account, body="Hi, K400 price?")
    account_id = account.id
    db.close()
    r = client.get(f"/whatsapp/{account_id}/8613800000000")
    assert r.status_code == 200
    assert "AI 起草回复" in r.text
    assert "AI 起草模板正文" in r.text
    assert "/api/ai/whatsapp-reply" in r.text
    assert "/api/ai/template-wording" in r.text
