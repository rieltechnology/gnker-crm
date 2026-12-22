"""WhatsApp automation + AI auto-reply (batch 3), default OFF.

Guardrails (owner-approved 2026-12-21, brief 2026-12-22):
- Master switch default OFF; welcome / keyword / AI each separately
  switchable, all default OFF. Nothing sends until the owner turns
  the master switch on in /whatsapp/automation (admin only).
- Auto-replies are free-form text inside the 24h customer-service
  window only — never template sends, so automation cannot spend
  money (template broadcast is batch 2, separately capped at $0).
- AI answers only from the knowledge base (CRM product data +
  approved static facts, editable in settings), never quotes
  prices, never claims CE/FCC/RoHS certificates, 工贸一体 with
  partner factories wording, replies in the customer's language,
  and hands off to a human (internal note + email alert) whenever
  it cannot answer from the KB.
- Per-conversation daily AI cap (default 5). A conversation whose
  internal note contains 需人工 is paused for automation until a
  human clears the note — the AI never talks over a human.

Settings live in app_settings (no migration). Daily counters are a
small JSON blob in app_settings; per-conversation counts are
derived from the auto:* marker on outgoing message rows.
"""

import json
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models import (
    MessageDirection,
    Product,
    WhatsappAccount,
    WhatsappConversation,
    WhatsappMessage,
)
from app.models.product import SPEC_FIELDS
from app.services import app_settings, whatsapp_api
from app.services.web_chat import HANDOFF_MARKER

ENABLED_SETTING_KEY = "whatsapp_auto_enabled"
WELCOME_ENABLED_SETTING_KEY = "whatsapp_auto_welcome_enabled"
WELCOME_TEXT_SETTING_KEY = "whatsapp_auto_welcome_text"
AI_ENABLED_SETTING_KEY = "whatsapp_auto_ai_enabled"
AI_DAILY_CAP_SETTING_KEY = "whatsapp_auto_ai_daily_cap"
HANDOFF_KEYWORDS_SETTING_KEY = "whatsapp_auto_handoff_keywords"
RULES_SETTING_KEY = "whatsapp_auto_keyword_rules"
KB_SETTING_KEY = "whatsapp_auto_kb_text"
COUNTERS_SETTING_KEY = "whatsapp_auto_daily_counters"

DEFAULT_AI_DAILY_CAP = 5
ALERT_EMAIL = "sales@gnker.com"
HANDOFF_NOTE_MARKER = "需人工"
AUTO_TEMPLATE_PREFIX = "auto:"

DEFAULT_WELCOME_TEXT = (
    "Hello, thank you for contacting GNKER. We supply wireless "
    "presentation remotes and all-in-one PCs for OEM/ODM under your "
    "own brand. Please tell us which product you are interested in "
    "and your estimated quantity, and we will reply within 1 "
    "business day."
)

DEFAULT_HANDOFF_KEYWORDS = "human, agent, 人工， 报价， price, quotation, quote"

# Approved static facts (same wording as the web-chat guardrails).
# No prices, no certification claims, partner factories only.
STATIC_FACTS = """- MOQ starts from 10 units per model.
- Samples are ready in 3-5 working days. Samples are charged, and the sample cost is credited toward the first bulk order.
- Production takes about 1 week after sample approval and order confirmation.
- Warranty is 1 year.
- We are a trading-and-manufacturing partner (工贸一体） working with partner factories in Shenzhen. NEVER say we own our own factory.
- OEM/ODM customization is available, including logo on the product and custom packaging.
- CE/FCC/RoHS certification is arranged according to the customer's market requirements on request; we do not claim to hold certificates.
- We reply to inquiries within 1 business day. Contact: sales@gnker.com."""

# Spec fields never fed to the AI: certifications (no cert claims)
# is the only structured one; prices/notes are not spec fields and
# are excluded by construction below.
_KB_EXCLUDED_SPEC_ATTRS = {"certifications"}


def _truthy(value: str) -> bool:
    return (value or "").strip().lower() in ("on", "true", "1", "yes")


def get_automation_settings(db: Session) -> dict:
    return {
        "enabled": app_settings.get_bool_setting(db, ENABLED_SETTING_KEY, False),
        "welcome_enabled": app_settings.get_bool_setting(
            db, WELCOME_ENABLED_SETTING_KEY, False
        ),
        "welcome_text": (
            app_settings.get_setting(db, WELCOME_TEXT_SETTING_KEY).strip()
            or DEFAULT_WELCOME_TEXT
        ),
        "ai_enabled": app_settings.get_bool_setting(
            db, AI_ENABLED_SETTING_KEY, False
        ),
        "ai_daily_cap": app_settings.get_int_setting(
            db, AI_DAILY_CAP_SETTING_KEY, DEFAULT_AI_DAILY_CAP,
            min_value=0, max_value=100,
        ),
        "handoff_keywords": (
            app_settings.get_setting(db, HANDOFF_KEYWORDS_SETTING_KEY).strip()
            or DEFAULT_HANDOFF_KEYWORDS
        ),
        "rules": get_rules(db),
        "kb_text": app_settings.get_setting(db, KB_SETTING_KEY),
    }


def save_automation_settings(
    db: Session,
    *,
    enabled: bool,
    welcome_enabled: bool,
    welcome_text: str,
    ai_enabled: bool,
    ai_daily_cap: int,
    handoff_keywords: str,
    kb_text: str,
) -> None:
    app_settings.set_setting(db, ENABLED_SETTING_KEY, "true" if enabled else "false")
    app_settings.set_setting(
        db, WELCOME_ENABLED_SETTING_KEY, "true" if welcome_enabled else "false"
    )
    app_settings.set_setting(db, WELCOME_TEXT_SETTING_KEY, (welcome_text or "").strip())
    app_settings.set_setting(
        db, AI_ENABLED_SETTING_KEY, "true" if ai_enabled else "false"
    )
    cap = max(0, min(100, int(ai_daily_cap)))
    app_settings.set_setting(db, AI_DAILY_CAP_SETTING_KEY, str(cap))
    app_settings.set_setting(
        db, HANDOFF_KEYWORDS_SETTING_KEY, (handoff_keywords or "").strip()
    )
    app_settings.set_setting(db, KB_SETTING_KEY, (kb_text or "").strip())


# ---- Keyword rules (JSON list in app_settings) ----

def get_rules(db: Session) -> list[dict]:
    raw = app_settings.get_json_setting(db, RULES_SETTING_KEY)
    rules = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            keyword = str(item.get("keyword") or "").strip()
            reply = str(item.get("reply") or "").strip()
            if not keyword or not reply:
                continue
            rules.append(
                {
                    "keyword": keyword,
                    "match": "exact" if item.get("match") == "exact" else "contains",
                    "reply": reply,
                    "enabled": bool(item.get("enabled", True)),
                }
            )
    return rules


def save_rules(db: Session, rules: list[dict]) -> None:
    app_settings.set_setting(
        db, RULES_SETTING_KEY, json.dumps(rules, ensure_ascii=False)
    )


def add_rule(db: Session, keyword: str, match: str, reply: str) -> bool:
    keyword = (keyword or "").strip()
    reply = (reply or "").strip()
    if not keyword or not reply:
        return False
    rules = get_rules(db)
    rules.append(
        {
            "keyword": keyword,
            "match": "exact" if match == "exact" else "contains",
            "reply": reply,
            "enabled": True,
        }
    )
    save_rules(db, rules)
    return True


def delete_rule(db: Session, index: int) -> bool:
    rules = get_rules(db)
    if not 0 <= index < len(rules):
        return False
    del rules[index]
    save_rules(db, rules)
    return True


def toggle_rule(db: Session, index: int) -> bool:
    rules = get_rules(db)
    if not 0 <= index < len(rules):
        return False
    rules[index]["enabled"] = not rules[index]["enabled"]
    save_rules(db, rules)
    return True


def _keyword_matches(keyword: str, text: str, match: str = "contains") -> bool:
    """Case-insensitive match. ASCII keywords match on word
    boundaries in contains mode so 'agent' does not fire on
    'management'; non-ASCII (e.g. 人工） matches as substring."""
    keyword = (keyword or "").strip()
    text = (text or "").strip()
    if not keyword or not text:
        return False
    if match == "exact":
        return text.lower() == keyword.lower()
    if keyword.isascii():
        return (
            re.search(
                r"(?<![A-Za-z0-9])" + re.escape(keyword) + r"(?![A-Za-z0-9])",
                text,
                flags=re.IGNORECASE,
            )
            is not None
        )
    return keyword.lower() in text.lower()


def _split_keywords(raw: str) -> list[str]:
    parts = re.split(r"[,，、;；\n]+", raw or "")
    return [p.strip() for p in parts if p.strip()]


# ---- Knowledge base ----

def build_default_kb(db: Session) -> str:
    """KB prefilled from CRM product data + approved static facts.

    Prices and the certifications field are never included."""
    lines = ["Company facts:", STATIC_FACTS, "", "Products:"]
    products = db.query(Product).order_by(Product.category, Product.name).all()
    if not products:
        lines.append("- (no products in CRM yet)")
    for product in products:
        head = f"- {product.name}"
        if product.category:
            head += f" ({product.category})"
        lines.append(head)
        if (product.spec or "").strip():
            lines.append(f"  {product.spec.strip()}")
        for attr, _label, _kind in SPEC_FIELDS:
            if attr in _KB_EXCLUDED_SPEC_ATTRS:
                continue
            value = getattr(product, attr, None)
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            lines.append(f"  {attr}: {str(value).strip()}")
    return "\n".join(lines)


def effective_kb(db: Session) -> str:
    stored = app_settings.get_setting(db, KB_SETTING_KEY).strip()
    return stored or build_default_kb(db)


def system_prompt(kb_text: str) -> str:
    return f"""You are the WhatsApp assistant for GNKER (RIELTECH), helping Anna, our Sales Manager. You answer B2B buyers asking about our wireless presentation remotes and all-in-one PCs, sold OEM/ODM under the buyer's own brand.

Answer ONLY from the knowledge base below. If the answer is not in the knowledge base, do not guess — hand off to a human.

Knowledge base:
{kb_text}

Hard rules — never break these:
- NEVER quote prices, discounts, or shipping costs. If asked about price, hand off to a human.
- NEVER claim we hold CE, FCC, or RoHS certificates. Certification can only be described as arranged according to the customer's market requirements.
- NEVER invent product specifications, certifications, or commitments not in the knowledge base.
- We are a trading-and-manufacturing partner （工贸一体） working with partner factories in Shenzhen. NEVER say we own our own factory.
- Only discuss GNKER products and ordering. Politely decline unrelated topics.
- Reply in the customer's language. Keep replies short, warm, and professional, suitable for WhatsApp. Ask at most one question at a time.

Hand off to a human by ending your reply with the exact marker {HANDOFF_MARKER} (on its own, after your message) when ANY of these is true:
- the customer asks for a quotation or price, complains, or discusses payment terms;
- you cannot answer confidently from the knowledge base above.
When handing off, tell the customer Anna will follow up within 1 business day."""


# ---- Daily counters (Asia/Shanghai calendar day) ----

_SHANGHAI = timezone(timedelta(hours=8))


def _today_key(now: datetime | None = None) -> str:
    moment = now or datetime.utcnow()
    return moment.replace(tzinfo=timezone.utc).astimezone(_SHANGHAI).strftime(
        "%Y-%m-%d"
    )


def _day_start_utc(now: datetime | None = None) -> datetime:
    moment = (now or datetime.utcnow()).replace(tzinfo=timezone.utc)
    shanghai_midnight = moment.astimezone(_SHANGHAI).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return shanghai_midnight.astimezone(timezone.utc).replace(tzinfo=None)


def _bump_counter(db: Session, kind: str) -> None:
    raw = app_settings.get_json_setting(db, COUNTERS_SETTING_KEY)
    counters = raw if isinstance(raw, dict) else {}
    today = _today_key()
    day = counters.get(today) if isinstance(counters.get(today), dict) else {}
    day[kind] = int(day.get(kind) or 0) + 1
    counters[today] = day
    # Keep only the last 31 days so the blob stays small.
    for key in sorted(counters)[:-31]:
        del counters[key]
    app_settings.set_setting(
        db, COUNTERS_SETTING_KEY, json.dumps(counters, ensure_ascii=False)
    )


def today_counts(db: Session) -> dict:
    raw = app_settings.get_json_setting(db, COUNTERS_SETTING_KEY)
    day = {}
    if isinstance(raw, dict) and isinstance(raw.get(_today_key()), dict):
        day = raw[_today_key()]
    return {
        "welcome": int(day.get("welcome") or 0),
        "keyword": int(day.get("keyword") or 0),
        "ai": int(day.get("ai") or 0),
        "handoff": int(day.get("handoff") or 0),
    }


def conversation_auto_today(
    db: Session, account_id: int, wa_id: str, kind: str | None = None
) -> int:
    """Auto-replies sent today (Shanghai) in one conversation,
    derived from the auto:* marker on outgoing rows."""
    query = db.query(WhatsappMessage).filter(
        WhatsappMessage.account_id == account_id,
        WhatsappMessage.wa_id == wa_id,
        WhatsappMessage.direction == MessageDirection.OUTGOING,
        WhatsappMessage.created_at >= _day_start_utc(),
        WhatsappMessage.status.in_(("sent", "delivered", "read")),
    )
    if kind:
        query = query.filter(
            WhatsappMessage.template_name == f"{AUTO_TEMPLATE_PREFIX}{kind}"
        )
    else:
        query = query.filter(
            WhatsappMessage.template_name.like(f"{AUTO_TEMPLATE_PREFIX}%")
        )
    return query.count()


# ---- Sending / handoff ----

def _send_auto(
    db: Session, account: WhatsappAccount, wa_id: str, text: str, kind: str
) -> bool:
    """Send one free-form auto-reply inside the 24h window and
    record it with the auto:* marker. Never raises."""
    from app.services.whatsapp_sync import (
        access_token,
        match_person_company,
        touch_conversation_outbound,
        window_status,
    )

    text = (text or "").strip()
    if not text:
        return False
    # Batch B: blocklist hits are never auto-sent (welcome text is
    # owner-written and exempt; AI/keyword replies are checked).
    if kind in ("ai", "keyword"):
        from app.services.ai_draft_guard import check_blocklist

        hits = check_blocklist(db, text)
        if hits:
            print(
                f"[whatsapp_auto] auto-reply blocked by blocklist: {hits}",
                flush=True,
            )
            return False
    open_, _until = window_status(db, account.id, wa_id)
    if not open_:
        print("[whatsapp_auto] 24h window closed; auto-reply skipped", flush=True)
        return False
    token = access_token(account)
    if not token:
        print("[whatsapp_auto] no token; auto-reply skipped", flush=True)
        return False
    company_id, person_id = match_person_company(db, wa_id)
    try:
        wamid = whatsapp_api.send_text(account.phone_number_id, token, wa_id, text)
    except Exception as exc:  # noqa: BLE001 — automation must not break intake
        db.add(
            WhatsappMessage(
                account_id=account.id,
                provider_id=None,
                direction=MessageDirection.OUTGOING,
                wa_id=wa_id,
                body_text=text,
                msg_type="text",
                template_name=f"{AUTO_TEMPLATE_PREFIX}{kind}",
                category="service",
                status="failed",
                status_error=str(exc)[:500],
                company_id=company_id,
                person_id=person_id,
            )
        )
        db.commit()
        print(f"[whatsapp_auto] send failed: {exc}", flush=True)
        return False
    db.add(
        WhatsappMessage(
            account_id=account.id,
            provider_id=wamid,
            direction=MessageDirection.OUTGOING,
            wa_id=wa_id,
            body_text=text,
            msg_type="text",
            template_name=f"{AUTO_TEMPLATE_PREFIX}{kind}",
            category="service",
            status="sent",
            company_id=company_id,
            person_id=person_id,
        )
    )
    db.commit()
    touch_conversation_outbound(db, account.id, wa_id)
    _bump_counter(db, kind)
    return True


def send_handoff_alert(
    db: Session, account: WhatsappAccount, wa_id: str, reason: str,
    customer_text: str,
) -> bool:
    """Email alert to sales@gnker.com, same facility as web chat.
    Best-effort; never raises."""
    try:
        from app.services.mail_send import default_from_account, send_mail

        mail_account = default_from_account(db)
        if mail_account is None:
            print("[whatsapp_auto] no mail account; alert skipped", flush=True)
            return False
        lines = [
            f"号码：{account.name}（{account.phone_number}）",
            f"客户 WhatsApp：{wa_id}",
            f"转人工原因：{reason}",
            f"客户最新消息：{customer_text or '-'}",
            "",
            f"在工作台回复：https://crm.gnker.com/whatsapp/{account.id}/{wa_id}",
        ]
        send_mail(
            db,
            mail_account,
            [ALERT_EMAIL],
            [],
            "[GNKER WhatsApp] 客户需要人工跟进",
            "\n".join(lines),
            track=False,
        )
        return True
    except Exception as exc:  # noqa: BLE001 — alert must never break intake
        print(f"[whatsapp_auto] alert mail failed: {exc}", flush=True)
        return False


def _handoff(
    db: Session, account: WhatsappAccount, wa_id: str, reason: str,
    customer_text: str,
) -> str:
    """Mark the conversation 需人工 (pending) + email alert.

    Idempotent per episode: if the note already carries the marker,
    no second alert is sent until a human clears the note."""
    from app.services.whatsapp_sync import get_or_create_conversation
    from app.models.whatsapp import CONVERSATION_STATUS_PENDING

    conversation = get_or_create_conversation(db, account.id, wa_id)
    already = HANDOFF_NOTE_MARKER in (conversation.internal_note or "")
    conversation.status = CONVERSATION_STATUS_PENDING
    if not already:
        stamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
        note_line = f"{HANDOFF_NOTE_MARKER}（{reason}，{stamp}）"
        conversation.internal_note = (
            f"{conversation.internal_note}\n{note_line}".strip()
            if conversation.internal_note
            else note_line
        )
    conversation.updated_at = datetime.utcnow()
    db.add(conversation)
    db.commit()
    if not already:
        _bump_counter(db, "handoff")
        send_handoff_alert(db, account, wa_id, reason, customer_text)
    return "handoff"


def _ai_reply(
    db: Session, account: WhatsappAccount, wa_id: str, customer_text: str
) -> str:
    from app.services import ai_chain

    rows = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account.id,
            WhatsappMessage.wa_id == wa_id,
        )
        .order_by(WhatsappMessage.id.desc())
        .limit(20)
        .all()
    )
    rows.reverse()
    messages = [{"role": "system", "content": system_prompt(effective_kb(db))}]
    for row in rows:
        if not (row.body_text or "").strip():
            continue
        role = (
            "user"
            if row.direction == MessageDirection.INCOMING
            else "assistant"
        )
        messages.append({"role": role, "content": row.body_text})
    try:
        text = ai_chain.complete(messages, max_tokens=400, temperature=0.4, db=db)
    except Exception as exc:  # noqa: BLE001 — degrade to human handoff
        print(f"[whatsapp_auto] AI reply failed: {exc}", flush=True)
        return _handoff(db, account, wa_id, "AI 回复失败", customer_text)
    text = (text or "").strip()
    handoff = HANDOFF_MARKER in text
    if handoff:
        text = text.replace(HANDOFF_MARKER, "").strip()
    if text:
        from app.services.ai_draft_guard import check_blocklist

        if check_blocklist(db, text):
            return _handoff(
                db, account, wa_id, "AI 回复命中拦截清单，未自动发送",
                customer_text,
            )
        _send_auto(db, account, wa_id, text, "ai")
    if handoff or not text:
        return _handoff(
            db, account, wa_id, "AI 无法从知识库回答", customer_text
        )
    return "ai"


def handle_inbound(
    db: Session, account: WhatsappAccount, message: WhatsappMessage
) -> str:
    """Automation for one stored inbound message. Returns the
    action taken: off / paused / handoff / keyword / welcome / ai /
    none. Never raises — webhook intake must always succeed."""
    try:
        settings_ = get_automation_settings(db)
        if not settings_["enabled"]:
            return "off"
        wa_id = message.wa_id
        text = (message.body_text or "").strip()
        is_text = message.msg_type == "text" and bool(text)

        conversation = (
            db.query(WhatsappConversation)
            .filter(
                WhatsappConversation.account_id == account.id,
                WhatsappConversation.wa_id == wa_id,
            )
            .first()
        )
        if conversation is not None and HANDOFF_NOTE_MARKER in (
            conversation.internal_note or ""
        ):
            # A human owns this conversation until the note is cleared.
            return "paused"

        # 1) Handoff keywords win over everything.
        if is_text:
            for keyword in _split_keywords(settings_["handoff_keywords"]):
                if _keyword_matches(keyword, text):
                    return _handoff(
                        db, account, wa_id,
                        f"客户提到「{keyword}」", text,
                    )
            # 2) Keyword rules.
            for rule in settings_["rules"]:
                if rule["enabled"] and _keyword_matches(
                    rule["keyword"], text, rule["match"]
                ):
                    sent = _send_auto(db, account, wa_id, rule["reply"], "keyword")
                    return "keyword" if sent else "none"
        # 3) Welcome on the first-ever inbound from this wa_id.
        if settings_["welcome_enabled"]:
            inbound_count = (
                db.query(WhatsappMessage)
                .filter(
                    WhatsappMessage.account_id == account.id,
                    WhatsappMessage.wa_id == wa_id,
                    WhatsappMessage.direction == MessageDirection.INCOMING,
                )
                .count()
            )
            if inbound_count <= 1:
                sent = _send_auto(
                    db, account, wa_id, settings_["welcome_text"], "welcome"
                )
                return "welcome" if sent else "none"
        # 4) AI auto-reply, capped per conversation per day.
        if settings_["ai_enabled"] and is_text:
            if conversation_auto_today(db, account.id, wa_id, "ai") >= (
                settings_["ai_daily_cap"]
            ):
                return _handoff(
                    db, account, wa_id, "AI 今日回复已达上限", text
                )
            return _ai_reply(db, account, wa_id, text)
        return "none"
    except Exception as exc:  # noqa: BLE001 — never break webhook 200
        print(f"[whatsapp_auto] handle_inbound failed: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass
        return "none"
