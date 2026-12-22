"""AI draft endpoints (JSON, authenticated).

One-click AI drafting, embedded where the user writes — modeled on
Twenty's built-in AI. Every endpoint returns a draft as text; the
draft is inserted into the composer for the user to review and edit.
Nothing here ever sends anything (no mail, no WhatsApp message, no
template creation).

Drafting runs through the AI chain (app/services/ai_chain.py):
custom slots 1-5, then Agnes, then DeepSeek when its key is set —
so one provider's rate limit no longer kills drafting. When no
provider at all is configured the endpoints answer 503 and the UI
renders the buttons disabled with a hint.
"""

import re

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import (
    Message,
    MessengerAccount,
    MessengerMessage,
    Person,
    Product,
    WhatsappAccount,
    WhatsappMessage,
)
from app.models.web_chat import WebChatConversation, WebChatMessage
from app.services import ai_chain, ai_draft_guard
from app.services.auth import get_current_user

router = APIRouter(tags=["ai"])

_TAG_RE = re.compile(r"<[^>]+>")


def _not_configured():
    return JSONResponse(
        {"ok": False, "error": "未配置任何 AI：请在设置页填一个 AI 的 Key（如 Gemini），或在服务器 .env 里设置 AGNES_API_KEY 后重启。"},
        status_code=503,
    )


def _ai_error(exc: ai_chain.AIChainError):
    return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


def _guarded(db, user, channel, ref, customer_text, draft_fn):
    """Batch B draft pipeline: blocklist + KB sources + decision
    log. Returns the JSON response (draft only, never sent)."""
    try:
        result = ai_draft_guard.prepare_draft(
            db, channel=channel, conversation_ref=ref,
            user_id=getattr(user, "id", None),
            customer_text=customer_text, draft_fn=draft_fn,
        )
    except ai_chain.AIChainError as e:
        return _ai_error(e)
    return JSONResponse({"ok": True, "ai": True, **result})


@router.post("/api/ai/draft-log/{log_id}/outcome")
def ai_draft_outcome(log_id: int, payload: dict,
                     db: Session = Depends(get_db),
                     user=Depends(get_current_user)):
    """Staff outcome for a draft: sent / edited / discarded."""
    ok = ai_draft_guard.record_outcome(
        db, log_id, str(payload.get("outcome") or "")
    )
    return JSONResponse({"ok": ok})


def _mail_body_text(message: Message) -> str:
    body = (message.body_text or "").strip()
    if body:
        return body
    html = (message.body_html or "").strip()
    if not html:
        return ""
    return _TAG_RE.sub(" ", html).strip()


# ---- Mail reply ----

@router.post("/api/ai/mail-reply")
def ai_mail_reply(payload: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not ai_chain.is_configured():
        return _not_configured()
    try:
        message_id = int(payload.get("message_id") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail="message not found")
    message = db.get(Message, message_id)
    if message is None:
        raise HTTPException(status_code=404, detail="message not found")
    thread = []
    if message.thread_id:
        thread = (
            db.query(Message)
            .filter(
                Message.account_id == message.account_id,
                Message.thread_id == message.thread_id,
                Message.is_deleted == False,  # noqa: E712
            )
            .order_by(Message.received_at.asc().nulls_last(), Message.id.asc())
            .limit(10)
            .all()
        )
    if not thread:
        thread = [message]
    blocks = [
        {
            "sender": m.sender,
            "subject": m.subject,
            "body": _mail_body_text(m),
        }
        for m in thread
    ]
    customer_text = " ".join(
        b["body"] for b in blocks if b["sender"] != "sales@example.com"
    ) or (blocks[-1]["body"] if blocks else "")
    return _guarded(
        db, user, "email", str(message.id), customer_text,
        lambda sources: ai_chain.draft_mail_reply(blocks),
    )


# ---- Product / quote description ----

@router.post("/api/ai/product-description")
def ai_product_description(payload: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not ai_chain.is_configured():
        return _not_configured()
    product = None
    product_id = payload.get("product_id")
    if product_id is not None:
        try:
            product = db.get(Product, int(product_id))
        except (TypeError, ValueError):
            product = None
        if product is None:
            raise HTTPException(status_code=404, detail="product not found")
    name = (payload.get("name") or (product.name if product else "") or "").strip()
    sku = (payload.get("sku") or (product.sku if product else "") or "").strip()
    category = (payload.get("category") or (product.category if product else "") or "").strip()
    spec = (payload.get("spec") or (product.spec if product else "") or "").strip()
    notes = (payload.get("notes") or (product.notes if product else "") or "").strip()
    style = (payload.get("style") or "full").strip()
    if style not in ("full", "line"):
        style = "full"
    try:
        draft = ai_chain.draft_product_description(
            name, sku=sku, category=category, spec=spec, notes=notes, style=style
        )
    except ai_chain.AIChainError as e:
        return _ai_error(e)
    return JSONResponse({"ok": True, "draft": draft, "ai": True})


# ---- WhatsApp ----

def _conversation(db: Session, account_id, wa_id: str):
    """Load the account + last 20 messages (chronological) + person name."""
    try:
        account_id = int(account_id or 0)
    except (TypeError, ValueError):
        return None, [], ""
    account = db.get(WhatsappAccount, account_id)
    if account is None:
        return None, [], ""
    wa_id = (wa_id or "").strip()
    if not wa_id:
        return account, [], ""
    messages = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account.id,
            WhatsappMessage.wa_id == wa_id,
        )
        .order_by(
            func.coalesce(WhatsappMessage.received_at, WhatsappMessage.created_at),
            WhatsappMessage.id,
        )
        .limit(100)
        .all()
    )
    # Last 20 for the prompt; chronological order preserved.
    messages = messages[-20:]
    person_name = ""
    for m in reversed(messages):
        if m.person_id:
            person = db.get(Person, m.person_id)
            if person is not None:
                person_name = person.name
            break
    if not person_name and messages:
        person_name = (messages[-1].customer_name or "").strip()
    return account, messages, person_name


def _wa_blocks(messages) -> list[dict]:
    return [
        {
            "direction": ("incoming" if m.direction.value == "incoming" else "outgoing"),
            "body": (m.body_text or "").strip(),
        }
        for m in messages
    ]


@router.post("/api/ai/whatsapp-reply")
def ai_whatsapp_reply(payload: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not ai_chain.is_configured():
        return _not_configured()
    account, messages, person_name = _conversation(
        db, payload.get("account_id"), payload.get("wa_id")
    )
    if account is None:
        raise HTTPException(status_code=404, detail="account not found")
    blocks = _wa_blocks(messages)
    customer_text = " ".join(
        b["body"] for b in blocks if b["direction"] == "incoming"
    )
    return _guarded(
        db, user, "whatsapp", wa_id if (wa_id := payload.get("wa_id")) else "",
        customer_text,
        lambda sources: ai_chain.draft_whatsapp_reply(
            blocks, person_name=person_name
        ),
    )


@router.post("/api/ai/messenger-reply")
def ai_messenger_reply(payload: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """AI draft for a Messenger conversation — draft only, the
    human reviews and sends from the console."""
    if not ai_chain.is_configured():
        return _not_configured()
    try:
        account_id = int(payload.get("account_id") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail="account not found")
    account = db.get(MessengerAccount, account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="account not found")
    psid = (payload.get("psid") or "").strip()
    messages = (
        db.query(MessengerMessage)
        .filter(
            MessengerMessage.account_id == account.id,
            MessengerMessage.psid == psid,
        )
        .order_by(
            func.coalesce(MessengerMessage.sent_at, MessengerMessage.created_at),
            MessengerMessage.id,
        )
        .limit(100)
        .all()
    )[-20:]
    blocks = [
        {"direction": m.direction, "body": (m.body_text or "").strip()}
        for m in messages
    ]
    customer_text = " ".join(
        b["body"] for b in blocks if b["direction"] == "incoming"
    )
    return _guarded(
        db, user, "messenger", psid, customer_text,
        lambda sources: ai_chain.draft_messenger_reply(blocks),
    )


@router.post("/api/ai/webchat-reply")
def ai_webchat_reply(payload: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """AI draft for a website-chat conversation — draft only."""
    if not ai_chain.is_configured():
        return _not_configured()
    try:
        conv_id = int(payload.get("conversation_id") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail="conversation not found")
    conv = db.get(WebChatConversation, conv_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    messages = (
        db.query(WebChatMessage)
        .filter(WebChatMessage.conversation_id == conv.id)
        .order_by(WebChatMessage.id.desc())
        .limit(20)
        .all()
    )[::-1]
    blocks = [
        {
            "direction": "incoming" if m.sender == "visitor" else "outgoing",
            "body": (m.body or "").strip(),
        }
        for m in messages
        if m.sender in ("visitor", "ai", "agent")
    ]
    customer_text = " ".join(
        b["body"] for b in blocks if b["direction"] == "incoming"
    )
    return _guarded(
        db, user, "webchat", str(conv.id), customer_text,
        lambda sources: ai_chain.draft_webchat_reply(blocks),
    )


@router.post("/api/ai/template-wording")
def ai_template_wording(payload: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not ai_chain.is_configured():
        return _not_configured()
    account, messages, person_name = _conversation(
        db, payload.get("account_id"), payload.get("wa_id")
    )
    if account is None:
        raise HTTPException(status_code=404, detail="account not found")
    try:
        draft = ai_chain.draft_template_wording(_wa_blocks(messages), person_name=person_name)
    except ai_chain.AIChainError as e:
        return _ai_error(e)
    return JSONResponse({"ok": True, "draft": draft, "ai": True})


# ---- Mail translation ----

from app.services import mail_translate


def _translate_guard(user):
    if mail_translate.rate_limited(f"user:{user.id}"):
        return JSONResponse(
            {"ok": False, "error": "翻译太频繁，请稍后再试。"},
            status_code=429,
        )
    return None


@router.post("/api/ai/mail-translate")
def ai_mail_translate(payload: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Translate one inbox message to Chinese (cached on the row)."""
    try:
        message_id = int(payload.get("message_id") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail="message not found")
    message = db.get(Message, message_id)
    if message is None:
        raise HTTPException(status_code=404, detail="message not found")
    cached = bool(
        (message.translated_body or "").strip()
        or (message.translated_subject or "").strip()
    )
    if not cached:
        if not ai_chain.is_configured():
            return _not_configured()
        limited = _translate_guard(user)
        if limited is not None:
            return limited
    try:
        subject, body, was_cached = mail_translate.translate_message(
            db, message
        )
    except mail_translate.TranslateError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    return JSONResponse(
        {
            "ok": True,
            "subject": subject,
            "draft": body,
            "cached": was_cached,
            "ai": True,
        }
    )


@router.post("/api/ai/mail-translate-draft")
def ai_mail_translate_draft(payload: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Translate a Chinese compose draft into business English."""
    if not ai_chain.is_configured():
        return _not_configured()
    limited = _translate_guard(user)
    if limited is not None:
        return limited
    try:
        subject, body = mail_translate.translate_draft(
            db,
            str(payload.get("subject") or ""),
            str(payload.get("body") or ""),
        )
    except mail_translate.TranslateError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    return JSONResponse(
        {"ok": True, "subject": subject, "draft": body, "ai": True}
    )
