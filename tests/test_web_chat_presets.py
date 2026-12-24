"""Web-chat presets (tawk migration) + GNKER logo + mail translation."""

import uuid

import pytest

from app.config import settings
from app.database import SessionLocal
from app.models import (
    MailAccount,
    MailProvider,
    Message,
    MessageDirection,
)
from app.models.web_chat import WebChatConversation, WebChatMessage
from app.services import mail_translate, web_chat_presets as presets
from app.services import web_chat as chat_service


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    chat_service.reset_rate_limits()
    mail_translate.reset_rate_limits()
    monkeypatch.setattr(settings, "agnes_api_key", "test-key")
    if not hasattr(chat_service, "_real_send_alert"):
        chat_service._real_send_alert = chat_service.send_alert
    monkeypatch.setattr(
        chat_service,
        "send_alert",
        lambda db, conv, subject, preview="": True,
    )
    yield
    chat_service.reset_rate_limits()
    mail_translate.reset_rate_limits()


def _mock_ai(monkeypatch, reply="AI reply"):
    calls = []

    def fake_complete(messages, max_tokens=800, temperature=0.7, db=None):
        calls.append(messages)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("app.services.ai_chain.complete", fake_complete)
    return calls


def _create_conv(client):
    resp = client.post(
        "/api/web-chat/conversations",
        json={"page": "https://www.gnker.com/", "language": "en-US"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["conversation"]["token"]


# ------------------------------------------------------------------
# Presets: seeding / storage
# ------------------------------------------------------------------

def test_presets_seed_defaults_from_tawk(client):
    db = SessionLocal()
    data = presets.get_presets(db)
    db.close()
    assert data["welcome"] == (
        "Hi, welcome to GNKER. How can we help you today?"
    )
    assert data["proactive"]["enabled"] is True
    assert data["proactive"]["delay_seconds"] == 30
    assert "OEM/ODM presentation remotes" in data["proactive"]["message"]
    assert len(data["faqs"]) == 8
    assert data["faqs"][0]["question"].startswith(
        "What is your minimum order quantity"
    )
    assert "10 units" in data["faqs"][0]["answer"]
    assert "+86 188 2376 3418" in data["faqs"][5]["answer"]
    assert [s["name"] for s in data["shortcuts"]] == [
        "greeting", "moq", "sample", "leadtime", "oem",
        "quote-info", "closing",
    ]
    blob = str(data)
    assert "18046650018" not in blob


def test_presets_saved_document_wins_over_defaults(client):
    db = SessionLocal()
    presets.save_presets(
        db,
        {
            "welcome": "Custom welcome",
            "proactive": {
                "enabled": False,
                "delay_seconds": 45,
                "message": "Custom popup",
            },
            "faqs": [],
            "shortcuts": [],
        },
    )
    data = presets.get_presets(db)
    db.close()
    # User cleared everything: defaults must not come back.
    assert data["welcome"] == "Custom welcome"
    assert data["faqs"] == []
    assert data["shortcuts"] == []
    assert data["proactive"]["enabled"] is False
    assert data["proactive"]["delay_seconds"] == 45


def test_public_presets_expose_questions_only(client):
    resp = client.get(
        "/api/web-chat/presets",
        headers={"Origin": "https://www.gnker.com"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert len(data["faqs"]) == 8
    assert all(set(f) == {"id", "question"} for f in data["faqs"])
    assert data["welcome"].startswith("Hi, welcome to GNKER")
    assert data["proactive"]["delay_seconds"] == 30
    # Answers and agent shortcuts never reach the visitor.
    blob = resp.text
    assert "shortcuts" not in blob
    assert "This is Anna" not in blob
    assert "credited toward your first bulk order" not in blob


def test_public_presets_reject_foreign_origin(client):
    resp = client.get(
        "/api/web-chat/presets",
        headers={"Origin": "https://evil.example.com"},
    )
    assert resp.status_code == 403


def test_faq_tap_answers_instantly_without_ai(client, monkeypatch):
    calls = _mock_ai(monkeypatch)
    token = _create_conv(client)
    resp = client.post(
        f"/api/web-chat/conversations/{token}/faq",
        json={"faq_id": "faq-moq"},
    )
    assert resp.status_code == 200, resp.text
    messages = resp.json()["messages"]
    assert [m["sender"] for m in messages] == ["visitor", "ai"]
    assert "minimum order quantity" in messages[0]["body"]
    assert "10 units per model" in messages[1]["body"]
    assert calls == []  # preset answer: AI never called
    db = SessionLocal()
    assert db.query(WebChatMessage).count() == 2
    db.close()


def test_faq_tap_unknown_or_disabled_404(client, monkeypatch):
    _mock_ai(monkeypatch)
    token = _create_conv(client)
    resp = client.post(
        f"/api/web-chat/conversations/{token}/faq",
        json={"faq_id": "faq-nope"},
    )
    assert resp.status_code == 404
    db = SessionLocal()
    data = presets.get_presets(db)
    data["faqs"][0]["enabled"] = False
    presets.save_presets(db, data)
    db.close()
    resp = client.post(
        f"/api/web-chat/conversations/{token}/faq",
        json={"faq_id": "faq-moq"},
    )
    assert resp.status_code == 404
    # Disabled FAQ also disappears from the public config.
    public = client.get("/api/web-chat/presets").json()
    assert all(f["id"] != "faq-moq" for f in public["faqs"])


def test_ai_prompt_includes_enabled_faq_knowledge(client, monkeypatch):
    calls = _mock_ai(monkeypatch)
    token = _create_conv(client)
    resp = client.post(
        f"/api/web-chat/conversations/{token}/messages",
        json={"body": "Do you have a minimum order?"},
    )
    assert resp.status_code == 200, resp.text
    system = calls[0][0]["content"]
    assert "Approved FAQ answers" in system
    assert "What is your minimum order quantity (MOQ)?" in system
    assert "NEVER quote prices" in system  # guardrails intact


def test_presets_config_page_render_and_save(client):
    resp = client.get("/web-chat/presets")
    assert resp.status_code == 200, resp.text
    assert "自动回复预设" in resp.text
    assert "What is your minimum order quantity" in resp.text
    assert "greeting" in resp.text
    assert "主动弹窗" in resp.text

    form = {
        "welcome": "Hello from GNKER",
        "proactive_enabled": "1",
        "proactive_delay": "20",
        "proactive_message": "Need a quotation?",
        "faq_id": ["faq-moq", ""],
        "faq_question": ["MOQ?", "New question?"],
        "faq_answer": ["10 units.", "New answer."],
        "faq_sort": ["1", "2"],
        "faq_enabled_0": "1",
        "faq_enabled_1": "1",
        "shortcut_id": ["sc-greeting", ""],
        "shortcut_name": ["greeting", ""],
        "shortcut_content": ["Hi there", ""],
        "shortcut_enabled_0": "1",
    }
    resp = client.post(
        "/web-chat/presets", data=form, follow_redirects=False
    )
    assert resp.status_code == 303
    db = SessionLocal()
    data = presets.get_presets(db)
    db.close()
    assert data["welcome"] == "Hello from GNKER"
    assert data["proactive"]["delay_seconds"] == 20
    assert [f["question"] for f in data["faqs"]] == [
        "MOQ?",
        "New question?",
    ]
    assert data["faqs"][1]["id"]  # generated id for the new row
    assert [s["name"] for s in data["shortcuts"]] == ["greeting"]
    # Public config reflects the save immediately.
    public = client.get("/api/web-chat/presets").json()
    assert public["welcome"] == "Hello from GNKER"
    assert public["proactive"]["delay_seconds"] == 20


def test_inbox_detail_shows_shortcut_chips(client):
    db = SessionLocal()
    conv = WebChatConversation(visitor_token="tok-shortcut-test")
    db.add(conv)
    db.commit()
    conv_id = conv.id
    db.close()
    resp = client.get(f"/web-chat/{conv_id}")
    assert resp.status_code == 200, resp.text
    assert "webchat-shortcut" in resp.text
    assert "greeting" in resp.text
    assert "This is Anna" in resp.text


def test_widget_has_faq_chips_and_proactive(client):
    resp = client.get("/static/js/web-chat-widget.js")
    assert resp.status_code == 200
    assert "/api/web-chat/presets" in resp.text
    assert "gc-faq" in resp.text
    assert "gnker-chat-proactive" in resp.text
    assert "sessionStorage" in resp.text
    assert "18046650018" not in resp.text


# ------------------------------------------------------------------
# Logo
# ------------------------------------------------------------------

def test_brand_logo_served_as_png(client):
    resp = client.get("/brand/logo.png")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/png")
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(resp.content) > 1000


def test_logo_rendered_in_sidebar_and_login(client):
    resp = client.get("/web-chat")
    assert resp.status_code == 200, resp.text
    assert 'class="brand-logo"' in resp.text
    assert 'src="/brand/logo.png"' in resp.text
    resp = client.get("/login")
    assert resp.status_code == 200, resp.text
    assert 'class="auth-brand-logo"' in resp.text
    assert 'src="/brand/logo.png"' in resp.text


# ------------------------------------------------------------------
# Mail translation
# ------------------------------------------------------------------

def _make_mail(db, subject="K400 quotation", body="Hello, MOQ 100 pcs."):
    account = MailAccount(
        name="Sales",
        provider=MailProvider.IMAP_SMTP,
        email=f"sales-{uuid.uuid4().hex[:8]}@example.com",
        can_send=True,
    )
    db.add(account)
    db.commit()
    msg = Message(
        account_id=account.id,
        provider_id=f"p-{uuid.uuid4().hex[:12]}",
        direction=MessageDirection.INCOMING,
        subject=subject,
        sender="alice@example.com",
        recipients="sales@example.com",
        body_text=body,
        folder="INBOX",
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return msg


def test_mail_translate_caches_and_skips_second_ai_call(
    client, monkeypatch
):
    db = SessionLocal()
    msg = _make_mail(db)
    msg_id = msg.id
    db.close()
    calls = _mock_ai(
        monkeypatch,
        reply="[[SUBJECT]]\nK400 报价\n[[BODY]]\n您好，最小起订量 100 件。",
    )
    resp = client.post(
        "/api/ai/mail-translate", json={"message_id": msg_id}
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["subject"] == "K400 报价"
    assert "100 件" in data["draft"]
    assert data["cached"] is False
    assert len(calls) == 1
    # Faithful-translation guardrails in the prompt.
    system = calls[0][0]["content"]
    assert "faithful" in system.lower()
    assert "exactly as written" in system

    resp = client.post(
        "/api/ai/mail-translate", json={"message_id": msg_id}
    )
    assert resp.status_code == 200
    assert resp.json()["cached"] is True
    assert len(calls) == 1  # cache hit: AI not called again
    db = SessionLocal()
    stored = db.get(Message, msg_id)
    assert stored.translated_subject == "K400 报价"
    assert stored.translated_at is not None
    db.close()


def test_mail_translate_failure_is_chinese_and_keeps_original(
    client, monkeypatch
):
    db = SessionLocal()
    msg = _make_mail(db)
    msg_id = msg.id
    db.close()
    _mock_ai(monkeypatch, reply=RuntimeError("provider down"))
    resp = client.post(
        "/api/ai/mail-translate", json={"message_id": msg_id}
    )
    assert resp.status_code == 502
    assert resp.json()["ok"] is False
    assert "翻译失败" in resp.json()["error"]
    db = SessionLocal()
    stored = db.get(Message, msg_id)
    assert stored.body_text == "Hello, MOQ 100 pcs."
    assert not stored.translated_body
    db.close()


def test_mail_translate_draft_to_english(client, monkeypatch):
    calls = _mock_ai(
        monkeypatch,
        reply="[[SUBJECT]]\nK400 quotation\n[[BODY]]\n"
        "Thank you for your inquiry. Our MOQ is 10 units.",
    )
    resp = client.post(
        "/api/ai/mail-translate-draft",
        json={"subject": "K400 报价", "body": "感谢询盘，我们 MOQ 10 件。"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["subject"] == "K400 quotation"
    assert "MOQ is 10 units" in data["draft"]
    system = calls[0][0]["content"]
    assert "professional business translator" in system
    assert "Do not add promises" in system


def test_mail_translate_draft_empty_rejected(client, monkeypatch):
    _mock_ai(monkeypatch)
    resp = client.post(
        "/api/ai/mail-translate-draft", json={"subject": "", "body": ""}
    )
    assert resp.status_code == 502
    assert "空" in resp.json()["error"]


def test_mail_detail_and_compose_have_translate_buttons(client):
    db = SessionLocal()
    msg = _make_mail(db)
    msg_id = msg.id
    db.close()
    resp = client.get(f"/mail/{msg_id}")
    assert resp.status_code == 200, resp.text
    assert "mail-translate-btn" in resp.text
    assert "翻译成中文" in resp.text
    assert "AI 起草回复" in resp.text  # existing AI draft untouched
    resp = client.get("/mail/compose")
    assert resp.status_code == 200, resp.text
    assert "translate-draft-btn" in resp.text
    assert "中文草稿译成英文" in resp.text


def test_talk_to_human_hands_off_alerts_once_and_stops_ai(
    client, monkeypatch
):
    calls = _mock_ai(monkeypatch)
    alerts = []
    monkeypatch.setattr(
        chat_service,
        "send_alert",
        lambda db, conv, subject: alerts.append(subject) or True,
    )
    token = _create_conv(client)
    resp = client.post(f"/api/web-chat/conversations/{token}/human", json={})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["already_human"] is False
    assert data["conversation"]["needs_human"] is True
    body = data["messages"][0]["body"]
    assert "1 business day" in body
    assert "+86 188 2376 3418" in body
    assert "sales@gnker.com" in body
    assert len(alerts) == 1
    assert "真人客服" in alerts[0]

    # Repeat tap: no duplicate message, no second alert.
    resp = client.post(f"/api/web-chat/conversations/{token}/human", json={})
    assert resp.status_code == 200
    assert resp.json()["already_human"] is True
    assert resp.json()["messages"] == []
    assert len(alerts) == 1

    # AI no longer auto-replies in this conversation.
    resp = client.post(
        f"/api/web-chat/conversations/{token}/messages",
        json={"body": "Anyone there?"},
    )
    assert resp.status_code == 200
    assert [m["sender"] for m in resp.json()["messages"]] == ["visitor"]
    assert calls == []


def test_human_message_editable_in_presets(client):
    public = client.get("/api/web-chat/presets").json()
    assert "Anna will reply" in public["human"]["message"]
    db = SessionLocal()
    data = presets.get_presets(db)
    data["human"]["message"] = "Custom human message."
    presets.save_presets(db, data)
    db.close()
    token = _create_conv(client)
    resp = client.post(f"/api/web-chat/conversations/{token}/human", json={})
    assert resp.json()["messages"][0]["body"] == "Custom human message."
    page = client.get("/web-chat/presets")
    assert "真人客服提示语" in page.text
    assert "Custom human message." in page.text


def test_widget_has_talk_to_human_button(client):
    resp = client.get("/static/js/web-chat-widget.js")
    assert resp.status_code == 200
    assert "Talk to a human" in resp.text
    assert "/human" in resp.text


# ---- Professional translation + glossary ----


def test_glossary_seeded_and_prompt_injects_it(client):
    db = SessionLocal()
    from app.services.translation import professional_prompt

    doc = presets.get_presets(db)
    terms = [g["term"] for g in doc["glossary"]]
    assert "presentation remote" in terms
    assert "partner factories" in terms
    prompt = professional_prompt(db, "de")
    assert "professional business translator" in prompt
    assert "Never translate word-for-word" in prompt
    assert "partner factories" in prompt
    assert "绝不译成 own factory" in prompt
    # Public presets never expose the glossary.
    assert "glossary" not in presets.public_presets(db)


def test_language_detection_rules():
    from app.services.language import detect_from_text, language_name

    assert detect_from_text(
        "Guten Tag, wir möchten eine Anfrage stellen und brauchen "
        "ein Angebot für unsere Firma."
    ) == "de"
    assert detect_from_text("请问最小起订量是多少？") == "zh"
    assert detect_from_text("こんにちは、見積もりをお願いします。") == "ja"
    assert detect_from_text("ok") == ""
    assert language_name("") == "未知语言"
    assert language_name("de") == "德语"


# ---- Chat two-way translation + language labels ----


def _make_conv(language="de", body="Guten Tag, wir brauchen ein Angebot."):
    db = SessionLocal()
    conv = WebChatConversation(
        visitor_token="tok-" + uuid.uuid4().hex[:16],
        language=language,
        source_page="https://www.gnker.com/",
    )
    db.add(conv)
    db.commit()
    chat_service.add_message(db, conv, "visitor", body)
    db.commit()
    conv_id, token = conv.id, conv.visitor_token
    db.close()
    return conv_id, token


def test_inbox_translates_visitor_message_and_caches(client, monkeypatch):
    from app.services import ai_chain

    calls = []

    def fake_complete(messages, **kwargs):
        calls.append(messages)
        return "您好，我们需要一份报价。"

    monkeypatch.setattr(ai_chain, "complete", fake_complete)
    conv_id, token = _make_conv()
    page = client.get(f"/web-chat/{conv_id}")
    assert page.status_code == 200
    assert "您好，我们需要一份报价。" in page.text
    assert "德语" in page.text  # language label
    assert "Guten Tag" in page.text  # original kept for reference
    assert len(calls) == 1
    # Second open hits the cache — no second AI call.
    client.get(f"/web-chat/{conv_id}")
    assert len(calls) == 1
    # List page also labels the language.
    listing = client.get("/web-chat")
    assert "德语" in listing.text


def test_agent_chinese_reply_translated_to_visitor_language(client, monkeypatch):
    from app.models.web_chat import WebChatMessage
    from app.services import ai_chain

    monkeypatch.setattr(
        ai_chain,
        "complete",
        lambda messages, **kw: "Vielen Dank, wir senden Ihnen ein Angebot.",
    )
    conv_id, token = _make_conv()
    resp = client.post(
        f"/web-chat/{conv_id}/reply",
        data={"body": "谢谢，我们会给您发报价。", "auto_translate": "1"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    db = SessionLocal()
    agent = (
        db.query(WebChatMessage)
        .filter_by(conversation_id=conv_id, sender="agent")
        .one()
    )
    assert agent.body.startswith("Vielen Dank")
    assert agent.original_body == "谢谢，我们会给您发报价。"
    # Visitor poll only ever sees the translation.
    poll = client.get(
        f"/api/web-chat/conversations/{token}/messages",
        headers={"Origin": "https://www.gnker.com"},
    )
    bodies = [m["body"] for m in poll.json()["messages"]]
    assert any(b.startswith("Vielen Dank") for b in bodies)
    assert not any("谢谢" in b for b in bodies)


def test_agent_reply_switch_off_and_english_not_retranslated(client, monkeypatch):
    from app.models.web_chat import WebChatMessage
    from app.services import ai_chain

    calls = []
    monkeypatch.setattr(
        ai_chain,
        "complete",
        lambda messages, **kw: calls.append(1) or "x",
    )
    conv_id, token = _make_conv(language="en", body="Hello, need a quote please.")
    # Switch off: Chinese goes as-is (agent's explicit choice).
    client.post(
        f"/web-chat/{conv_id}/reply",
        data={"body": "中文直发"},
        follow_redirects=False,
    )
    # English with switch on: no re-translation call.
    client.post(
        f"/web-chat/{conv_id}/reply",
        data={"body": "English direct", "auto_translate": "1"},
        follow_redirects=False,
    )
    db = SessionLocal()
    bodies = [
        m.body
        for m in db.query(WebChatMessage)
        .filter_by(conversation_id=conv_id, sender="agent")
        .all()
    ]
    assert bodies == ["中文直发", "English direct"]
    assert calls == []


def test_agent_reply_translation_failure_never_sends_chinese(client, monkeypatch):
    from app.models.web_chat import WebChatMessage
    from app.services import ai_chain

    def boom(messages, **kw):
        raise RuntimeError("down")

    monkeypatch.setattr(ai_chain, "complete", boom)
    conv_id, token = _make_conv()
    resp = client.post(
        f"/web-chat/{conv_id}/reply",
        data={"body": "这条不能误发", "auto_translate": "1"},
    )
    assert resp.status_code == 200
    assert "自动翻译失败，消息未发送" in resp.text
    assert "这条不能误发" in resp.text  # draft kept
    db = SessionLocal()
    assert (
        db.query(WebChatMessage)
        .filter_by(conversation_id=conv_id, sender="agent")
        .count()
        == 0
    )


def test_alert_mail_includes_language(client, monkeypatch):
    sent = {}
    import app.services.mail_send as mail_send

    monkeypatch.setattr(
        mail_send, "default_from_account", lambda db: object()
    )
    monkeypatch.setattr(
        mail_send,
        "send_mail",
        lambda db, account, to, cc, subject, body, **kw: sent.update(
            to=to, subject=subject, body=body
        ),
    )
    conv_id, token = _make_conv()
    db = SessionLocal()
    conv = db.get(WebChatConversation, conv_id)
    assert chat_service._real_send_alert(
        db, conv, "网站聊天新访客消息"
    ) is True
    assert "来信语言：德语（de）" in sent["body"]
    db.close()


# ---- Mail language label + voice alerts ----


def test_mail_language_label_and_unread_counts(client):
    db = SessionLocal()
    message = _make_mail(db)
    account_id = message.account_id
    message.subject = "Anfrage"
    message.body_text = (
        "Guten Tag, wir möchten eine Anfrage stellen und brauchen "
        "ein Angebot für unsere Firma. Vielen Dank."
    )
    db.commit()
    counts = client.get("/api/workbench/unread-counts")
    assert counts.status_code == 200
    data = counts.json()
    assert data["mail_unread"] >= 1
    assert data["latest_mail_lang"] == "德语"
    assert "web_chat_unread" in data
    detail = client.get(f"/mail/{message.id}")
    assert "来信语言" in detail.text
    assert "德语" in detail.text
    listing = client.get(f"/mail?account_id={account_id}")
    assert "德语" in listing.text
    # Voice toggle + script render in the workbench shell.
    assert "voice-alerts-toggle" in detail.text
    assert "点击页面后生效" in detail.text
    script = client.get("/static/js/voice-alerts.js")
    assert script.status_code == 200
    assert "speechSynthesis" in script.text
    assert "有新的网站聊天" in script.text



def test_mobile_install_page(client):
    page = client.get("/web-chat/install")
    assert page.status_code == 200
    assert "安卓" in page.text and "APK" in page.text
    assert "添加到主屏幕" in page.text
    assert "crm.gnker.com" in page.text
    listing = client.get("/web-chat")
    assert "/web-chat/install" in listing.text
    # Widget (visitor side) never mentions the install page.
    widget = client.get("/static/js/web-chat-widget.js")
    assert "web-chat/install" not in widget.text
    # Logged out: redirected to login, page not public.
    client.cookies.clear()
    resp = client.get("/web-chat/install", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)
    assert "/login" in resp.headers.get("location", "")


def test_presence_online_offline_setting(client):
    """Owner 2026-12-24: 网站聊天没有在线/不在线设置了. Presence switch
    in console list + presets page, visitor API + widget reflect it."""
    resp = client.get("/web-chat")
    assert resp.status_code == 200
    assert "在线中 · 切离线" in resp.text
    assert 'action="/web-chat/presence"' in resp.text
    # Toggle offline.
    resp = client.post("/web-chat/presence", data={"online": "0"},
                       follow_redirects=False)
    assert resp.status_code == 303
    resp = client.get("/web-chat")
    assert "离线中 · 切在线" in resp.text
    # Visitor API carries presence + offline message.
    resp = client.get("/api/web-chat/presets",
                      headers={"origin": "https://www.gnker.com"})
    assert resp.status_code == 200
    assert resp.json()["presence"]["online"] is False
    assert "offline" in resp.json()["presence"]["offline_message"].lower()
    # Presets page shows the setting.
    resp = client.get("/web-chat/presets")
    assert "客服在线状态" in resp.text and "离线留言提示" in resp.text
    # Widget renders presence.
    from pathlib import Path
    js = (Path(__file__).resolve().parent.parent
          / "app" / "static" / "js" / "web-chat-widget.js").read_text()
    assert "gc-presence" in js and "offline_message" in js
