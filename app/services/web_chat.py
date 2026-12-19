"""Website live-chat service: AI first reply, handoff, alerts.

Flow: a visitor message arrives through the public API. If the
conversation has not been handed to a human, the AI chain
(app/services/ai_chain.py) drafts the reply under a fixed guardrail
prompt. The AI signals a handoff by ending its reply with the
[[HANDOFF]] marker; the marker is stripped before the visitor sees
the text, the conversation is flagged needs_human, and an email
alert goes to sales@gnker.com. An agent reply in the workbench also
flags needs_human, so the AI never talks over a human.

Any AI failure degrades to a fixed fallback message — the visitor
never sees an error, and the conversation is flagged for a human so
nothing falls through the cracks.
"""

import hashlib
import time
from datetime import datetime

from sqlalchemy.orm import Session

from app.models.web_chat import (
    SENDER_AGENT,
    SENDER_AI,
    SENDER_SYSTEM,
    SENDER_VISITOR,
    STATUS_CLOSED,
    WebChatConversation,
    WebChatMessage,
)

ALERT_EMAIL = "sales@gnker.com"
WHATSAPP_DISPLAY = "+86 188 2376 3418"
HANDOFF_MARKER = "[[HANDOFF]]"
MAX_MESSAGE_CHARS = 2000
# How much thread history the AI sees (visitor/ai/agent turns).
AI_HISTORY_LIMIT = 20

FALLBACK_MESSAGE = (
    "Thank you for your message — we have received it and will reply "
    "within 1 business day. If you leave your email here, we can "
    f"follow up directly. You can also reach us on WhatsApp at "
    f"{WHATSAPP_DISPLAY}."
)

# Fixed guardrails. Business facts here are the approved public
# wording; do not add prices, discounts, certification claims,
# supplier names/models, or invented specifications.
SYSTEM_PROMPT = f"""You are the chat assistant for GNKER (RIELTECH), helping Anna, our Sales Manager. You answer questions from B2B buyers about our wireless presentation remotes and all-in-one PCs, sold OEM/ODM under the buyer's own brand.

Facts you may state:
- MOQ starts from 10 units per model.
- Samples are ready in 3-5 working days. Samples are charged, and the sample cost is credited toward the first bulk order.
- Production takes about 1 week after sample approval and order confirmation.
- Warranty is 1 year.
- We are a trading-and-manufacturing partner working with partner factories in Shenzhen. NEVER say we own our own factory.
- We reply to inquiries within 1 business day.
- OEM/ODM customization is available, including logo on the product and custom packaging.
- Contact: sales@gnker.com, WhatsApp {WHATSAPP_DISPLAY}.

Hard rules — never break these:
- NEVER quote prices, discounts, or shipping costs. If asked about price, ask for the model, estimated quantity, and their market/channel, and say we will prepare a quotation.
- NEVER claim we hold CE, FCC, or RoHS certificates. Certification can only be described as arranged according to the customer's market requirements.
- NEVER invent product specifications. If you are not sure of a spec, say we will confirm and reply.
- Only discuss GNKER products and ordering. Politely decline unrelated topics.
- Reply in the visitor's language. Keep replies short, warm, and professional. Ask at most one question at a time.

Hand off to a human by ending your reply with the exact marker {HANDOFF_MARKER} (on its own, after your message) when ANY of these is true:
- the visitor asks for a quotation or price and has given model/quantity/market details, or insists on a price;
- the visitor complains, reports a problem, or discusses payment terms;
- you cannot answer confidently from the facts above.
When handing off, tell the visitor Anna will follow up within 1 business day and invite them to leave their email here."""

# In-memory rate-limit buckets (single uvicorn process, same pattern
# as the inquiry intake). Keys are hashed IPs / conversation ids.
_rate_buckets: dict[str, list[float]] = {}


def hash_ip(ip: str) -> str:
    return hashlib.sha256((ip or "").encode("utf-8")).hexdigest()


def rate_limited(key: str, limit: int, window_seconds: int) -> bool:
    """True when `key` has hit `limit` events in the window.

    Records the event when allowed, so callers just check the result.
    """
    now = time.monotonic()
    bucket = [t for t in _rate_buckets.get(key, []) if now - t < window_seconds]
    if len(bucket) >= limit:
        _rate_buckets[key] = bucket
        return True
    bucket.append(now)
    _rate_buckets[key] = bucket
    return False


def reset_rate_limits() -> None:
    """Test helper: clear all buckets."""
    _rate_buckets.clear()


def add_message(
    db: Session, conversation: WebChatConversation, sender: str, body: str
) -> WebChatMessage:
    msg = WebChatMessage(
        conversation_id=conversation.id, sender=sender, body=body
    )
    db.add(msg)
    conversation.last_message_at = datetime.utcnow()
    db.flush()
    return msg


def unread_visitor_count(db: Session) -> int:
    return (
        db.query(WebChatMessage)
        .filter(
            WebChatMessage.sender == SENDER_VISITOR,
            WebChatMessage.is_read == False,  # noqa: E712
        )
        .count()
    )


def system_prompt(db: Session) -> str:
    """Guardrails + enabled FAQ presets as the AI knowledge base.

    Editing a preset in the workbench changes the chip answer and
    this wording together. The hard rules above always win over any
    preset text.
    """
    from app.services.web_chat_presets import faq_knowledge

    knowledge = faq_knowledge(db)
    if not knowledge:
        return SYSTEM_PROMPT
    return (
        SYSTEM_PROMPT
        + "\n\nApproved FAQ answers (use this exact wording and "
        "these facts when the visitor asks about the same topic; "
        "the hard rules above still win if anything conflicts):\n\n"
        + knowledge
    )


def _ai_history(db: Session, conversation: WebChatConversation) -> list[dict]:
    rows = (
        db.query(WebChatMessage)
        .filter(WebChatMessage.conversation_id == conversation.id)
        .order_by(WebChatMessage.id.desc())
        .limit(AI_HISTORY_LIMIT)
        .all()
    )
    rows.reverse()
    messages = [{"role": "system", "content": system_prompt(db)}]
    for row in rows:
        if row.sender == SENDER_VISITOR:
            messages.append({"role": "user", "content": row.body})
        elif row.sender in (SENDER_AI, SENDER_AGENT):
            messages.append({"role": "assistant", "content": row.body})
        # system rows are internal notes, never shown to the AI
    return messages


def ai_reply(db: Session, conversation: WebChatConversation) -> WebChatMessage:
    """Generate and store the AI reply for the latest visitor message.

    Never raises: on any failure the visitor gets the fallback
    message and the conversation is flagged for a human.
    """
    from app.services import ai_chain

    try:
        text = ai_chain.complete(
            _ai_history(db, conversation),
            max_tokens=400,
            temperature=0.4,
            db=db,
        )
    except Exception as exc:  # noqa: BLE001 — visitor must never see this
        print(f"[web_chat] AI reply failed: {exc}", flush=True)
        conversation.needs_human = True
        msg = add_message(db, conversation, SENDER_AI, FALLBACK_MESSAGE)
        send_alert(
            db,
            conversation,
            "AI 回复失败，网站聊天需要人工跟进",
        )
        return msg

    text = (text or "").strip()
    handoff = HANDOFF_MARKER in text
    if handoff:
        text = text.replace(HANDOFF_MARKER, "").strip()
    if not text:
        text = FALLBACK_MESSAGE
        handoff = True
    msg = add_message(db, conversation, SENDER_AI, text)
    if handoff and not conversation.needs_human:
        conversation.needs_human = True
        send_alert(db, conversation, "网站聊天已转人工，请跟进")
    return msg


def send_alert(
    db: Session, conversation: WebChatConversation, subject: str
) -> bool:
    """Email alert to sales@gnker.com via the existing mail facility.

    Best-effort: returns False (and logs) when no mail account is
    connected or sending fails — chat must keep working regardless.
    The workbench inbox + sidebar badge remain the primary signal.
    """
    try:
        from app.services.mail_send import default_from_account, send_mail

        account = default_from_account(db)
        if account is None:
            print("[web_chat] no mail account; alert skipped", flush=True)
            return False
        last = (
            db.query(WebChatMessage)
            .filter(
                WebChatMessage.conversation_id == conversation.id,
                WebChatMessage.sender == SENDER_VISITOR,
            )
            .order_by(WebChatMessage.id.desc())
            .first()
        )
        from app.services.language import language_name

        lang_code = conversation_language(db, conversation)
        lines = [
            f"会话 #{conversation.id}",
            f"来信语言：{language_name(lang_code)}"
            + (f"（{lang_code}）" if lang_code else ""),
            f"来源页面：{conversation.source_page or '-'}",
            f"访客邮箱：{conversation.visitor_email or '（未留）'}",
            f"最新访客消息：{last.body if last else '-'}",
            "",
            "在工作台「网站聊天」里回复：https://crm.gnker.com/web-chat/"
            f"{conversation.id}",
        ]
        send_mail(
            db,
            account,
            [ALERT_EMAIL],
            [],
            f"[GNKER 网站聊天] {subject}",
            "\n".join(lines),
            track=False,  # internal alert, not customer mail
        )
        return True
    except Exception as exc:  # noqa: BLE001 — alert must never break chat
        print(f"[web_chat] alert mail failed: {exc}", flush=True)
        return False


def close_conversation(db: Session, conversation: WebChatConversation) -> None:
    conversation.status = STATUS_CLOSED
    add_message(db, conversation, SENDER_SYSTEM, "会话已由客服关闭。")

def conversation_language(
    db: Session, conversation: WebChatConversation
) -> str:
    """Visitor language code: browser tag first, text detection as
    fallback (same result for the label, the alert mail, and the
    reply-translation target — never detected twice differently)."""
    from app.services.language import detect_from_text, normalize_tag

    code = normalize_tag(conversation.language)
    if code:
        return code
    rows = (
        db.query(WebChatMessage)
        .filter(
            WebChatMessage.conversation_id == conversation.id,
            WebChatMessage.sender == SENDER_VISITOR,
        )
        .order_by(WebChatMessage.id)
        .limit(5)
        .all()
    )
    for row in rows:
        code = detect_from_text(row.body)
        if code:
            return code
    return ""


def ensure_message_translations(
    db: Session, messages: list, limit: int = 20
) -> set:
    """Fill body_zh cache for visitor/AI messages (inbox reading).

    Returns ids that failed to translate this time — the inbox shows
    the original plus a small note, never blocks. Cached rows and
    already-Chinese rows never call the AI.
    """
    from app.services.language import contains_cjk
    from app.services.translation import TranslateError, translate_text

    failed = set()
    done = 0
    for msg in messages:
        if msg.sender not in (SENDER_VISITOR, SENDER_AI):
            continue
        if (msg.body_zh or "").strip() or not (msg.body or "").strip():
            continue
        if contains_cjk(msg.body):
            continue
        if done >= limit:
            break
        done += 1
        try:
            msg.body_zh = translate_text(db, msg.body, "zh")
            msg.translated_at = datetime.utcnow()
        except TranslateError:
            failed.add(msg.id)
    if done:
        db.commit()
    return failed

