"""WhatsApp webhook intake + status refresh + customer matching.

Webhook delivery is at-least-once: every incoming message is deduped
by (account, wamid), and status receipts only move forward (a stale
out-of-order receipt never overwrites a newer status).

All datetimes are stored naive UTC, like the rest of the app.
"""

import json
import os
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    Company,
    MessageDirection,
    Person,
    User,
    WhatsappAccount,
    WhatsappBroadcastRecipient,
    WhatsappConversation,
    WhatsappMessage,
    WhatsappTemplate,
    WhatsappWebhookEvent,
)
from app.models.whatsapp import (
    CONVERSATION_STATUS_DONE,
    CONVERSATION_STATUS_FOLLOWING,
    CONVERSATION_STATUS_PENDING,
)
from app.services import app_settings, attention, whatsapp_api
from app.services.crypto import decrypt_str, encrypt_str
from app.services.image_store import uploads_dir

WINDOW_HOURS = 24
# A pending conversation waiting longer than this since the
# customer's last inbound message is flagged red in the list.
WAITING_ALERT_HOURS = 4
MAX_MEDIA_BYTES = 10 * 1024 * 1024
EVENT_RETENTION_DAYS = 30

# Outgoing status order. A receipt only moves the row forward; a
# "failed" receipt never overwrites "read".
_STATUS_RANK = {"queued": 0, "sent": 1, "delivered": 2, "read": 3, "failed": 4}

_MEDIA_TYPES = {"image", "video", "document", "audio", "sticker"}

_MIME_TO_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "video/mp4": "mp4",
    "video/3gpp": "3gp",
    "audio/ogg": "ogg",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "application/pdf": "pdf",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-excel": "xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "text/plain": "txt",
}


# ---- Credentials ----

def get_credentials(account: WhatsappAccount) -> dict:
    if not account.credentials_encrypted:
        return {}
    try:
        return json.loads(decrypt_str(account.credentials_encrypted))
    except (ValueError, TypeError):
        return {}


def save_credentials(db: Session, account: WhatsappAccount, creds: dict) -> None:
    account.credentials_encrypted = encrypt_str(json.dumps(creds))
    db.add(account)


def access_token(account: WhatsappAccount) -> str:
    return (get_credentials(account).get("access_token") or "").strip()


# ---- Meta app config (webhook signature verification) ----
#
# The App Secret lives in app_settings, Fernet-encrypted like the
# WordPress Application Password, so the owner can paste it from
# developers.facebook.com without touching the server .env. The env
# WHATSAPP_APP_SECRET stays as a fallback. Never log or render the
# plaintext — the accounts page shows only a mask (last 4).

# GNKER Messaging, created 2026-12-21. Prefill only; the stored
# setting wins once the admin saves the form.
DEFAULT_WHATSAPP_APP_ID = "1651902379349603"
APP_ID_SETTING_KEY = "whatsapp_app_id"
APP_SECRET_SETTING_KEY = "whatsapp_app_secret"


def get_app_id(db: Session) -> str:
    return (
        app_settings.get_setting(db, APP_ID_SETTING_KEY).strip()
        or DEFAULT_WHATSAPP_APP_ID
    )


def _db_app_secret(db: Session) -> str:
    encrypted = app_settings.get_setting(db, APP_SECRET_SETTING_KEY).strip()
    if not encrypted:
        return ""
    try:
        return decrypt_str(encrypted).strip()
    except (ValueError, TypeError):
        return ""


def resolve_app_secret(db: Session | None) -> str:
    """Secret for webhook verification: DB-stored first, env fallback,
    "" when neither is configured (webhook then rejects everything)."""
    if db is not None:
        stored = _db_app_secret(db)
        if stored:
            return stored
    return (settings.whatsapp_app_secret or "").strip()


def app_secret_source(db: Session) -> str:
    """Where the effective secret comes from: "db", "env", or ""."""
    if _db_app_secret(db):
        return "db"
    if (settings.whatsapp_app_secret or "").strip():
        return "env"
    return ""


def masked_app_secret(db: Session) -> str:
    """Masked display of the DB-stored secret (last 4); "" when unset."""
    return app_settings.mask_key(_db_app_secret(db))


def save_app_config(
    db: Session, app_id: str, app_secret: str, clear_secret: bool = False
) -> None:
    """Save app id + secret. An empty secret keeps the stored one
    (the mask is never written back); clear_secret removes it so
    verification falls back to the env value."""
    app_settings.set_setting(db, APP_ID_SETTING_KEY, (app_id or "").strip())
    if clear_secret:
        app_settings.set_setting(db, APP_SECRET_SETTING_KEY, "")
    elif (app_secret or "").strip():
        app_settings.set_setting(
            db, APP_SECRET_SETTING_KEY, encrypt_str(app_secret.strip())
        )


# ---- Phone matching ----

def normalize_phone(raw: str | None) -> str:
    """Digits only: '+86 138 0000 0000' -> '8613800000000'."""
    return re.sub(r"\D", "", raw or "")


def parse_e164(raw: str | None) -> str | None:
    """User input -> E.164 digits (no '+'), or None when invalid.

    Accepts '+86 138 0000 0000', '0086 138…', '138…' (an 11-digit
    number starting with 1 is a Chinese mobile — +86 is assumed and
    the UI says so), and any other '+'-prefixed international number.
    Valid output is 7–15 digits, never starting with 0. Bare numbers
    shorter than 11 digits without a country code are rejected — the
    country cannot be guessed.
    """
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("+"):
        digits = re.sub(r"\D", "", text[1:])
    elif text.startswith("00"):
        digits = re.sub(r"\D", "", text[2:])
    else:
        digits = re.sub(r"\D", "", text)
        if len(digits) == 11 and digits.startswith("1"):
            digits = "86" + digits
    if not digits or not digits.isdigit():
        return None
    if digits.startswith("0"):
        return None
    if not 7 <= len(digits) <= 15:
        return None
    return digits


def match_person_company(db: Session, wa_id: str) -> tuple[int | None, int | None]:
    """Match a wa_id to a Person by phone, then take its company.

    Exact digits first, then the last 11 digits (covers a stored
    '+86 138…' against a wa_id '86138…' and a stored '138…' against
    the same wa_id). On several hits the newest person wins.
    """
    wa = normalize_phone(wa_id)
    if not wa:
        return None, None
    tail = wa[-11:] if len(wa) >= 11 else wa
    candidates = []
    for person in db.query(Person).filter(Person.phone != "").all():
        phone = normalize_phone(person.phone)
        if not phone:
            continue
        if phone == wa or phone == tail or phone[-11:] == tail:
            candidates.append(person)
    if not candidates:
        return None, None
    person = max(candidates, key=lambda p: p.id)
    return person.company_id, person.id


# ---- 24h window ----

def window_status(db: Session, account_id: int, wa_id: str) -> tuple[bool, datetime | None]:
    """(is_open, window_until). The window opens on the customer's
    latest incoming message and lasts 24 hours; each new incoming
    message resets it."""
    last = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account_id,
            WhatsappMessage.wa_id == wa_id,
            WhatsappMessage.direction == MessageDirection.INCOMING,
        )
        .order_by(WhatsappMessage.received_at.desc().nulls_last(),
                  WhatsappMessage.id.desc())
        .first()
    )
    if last is None or last.received_at is None:
        return False, None
    until = last.received_at + timedelta(hours=WINDOW_HOURS)
    return datetime.utcnow() < until, until


# ---- Conversations ----

def find_conversation(db: Session, account_id: int, wa_id: str):
    """Existing management row regardless of ownership filtering.

    The ownership loader criteria hide other sales' conversations
    from normal queries; a plain lookup would then miss the row and
    get_or_create would crash on the unique constraint. Callers that
    serve a user must check conversation_visible_to() first.
    """
    return (
        db.query(WhatsappConversation)
        .execution_options(skip_ownership_filter=True)
        .filter(
            WhatsappConversation.account_id == account_id,
            WhatsappConversation.wa_id == wa_id,
        )
        .first()
    )


def conversation_visible_to(db: Session, account_id: int, wa_id: str, user) -> bool:
    """Sales/readonly only see own + unassigned conversations.

    No management row yet = unassigned pool = visible. Admin/manager
    (and no user, e.g. webhook intake) see everything.
    """
    if user is None or not getattr(user, "sees_own_only", False):
        return True
    row = find_conversation(db, account_id, wa_id)
    if row is None:
        return True
    return row.assigned_user_id is None or row.assigned_user_id == user.id


def get_or_create_conversation(
    db: Session, account_id: int, wa_id: str
) -> WhatsappConversation:
    """The management row for (account, wa_id), created on first use.

    Idempotent: the unique constraint is the backstop, the lookup
    first is the normal path. Commits when it creates the row so
    callers (webhook intake, detail page) never lose it. The lookup
    bypasses ownership filtering so an existing row assigned to
    another salesperson is returned instead of crashing on the
    unique constraint — user-facing callers check visibility first.
    """
    from sqlalchemy.exc import IntegrityError

    row = find_conversation(db, account_id, wa_id)
    if row is None:
        acct = db.get(WhatsappAccount, account_id)
        row = WhatsappConversation(
            account_id=account_id, wa_id=wa_id,
            site_id=getattr(acct, "site_id", 1) or 1,
        )
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            row = find_conversation(db, account_id, wa_id)
            if row is None:
                raise
            return row
        db.refresh(row)
    return row


def touch_conversation_inbound(
    db: Session, account_id: int, wa_id: str, at: datetime | None = None
) -> WhatsappConversation:
    """A customer message arrived: (re)open as pending.

    A done conversation reopens too — the customer writing again
    always means someone owes a reply. last_inbound_at only moves
    forward (webhook redelivery of an older message must not
    rewind the waiting clock).
    """
    row = get_or_create_conversation(db, account_id, wa_id)
    if not row.assigned_user_id:
        from app.services.permissions import auto_assign
        auto_assign(db, row)
    when = at or datetime.utcnow()
    row.status = CONVERSATION_STATUS_PENDING
    if row.last_inbound_at is None or when > row.last_inbound_at:
        row.last_inbound_at = when
    row.updated_at = datetime.utcnow()
    db.add(row)
    db.commit()
    return row


def touch_conversation_outbound(
    db: Session, account_id: int, wa_id: str, at: datetime | None = None
) -> WhatsappConversation:
    """We replied: a pending conversation becomes following.

    Following/done are left alone — replying inside a done
    conversation (e.g. a template nudge) does not silently reopen
    the management state; only the customer writing does.
    """
    row = get_or_create_conversation(db, account_id, wa_id)
    when = at or datetime.utcnow()
    if row.status == CONVERSATION_STATUS_PENDING:
        row.status = CONVERSATION_STATUS_FOLLOWING
    if row.last_outbound_at is None or when > row.last_outbound_at:
        row.last_outbound_at = when
    row.updated_at = datetime.utcnow()
    db.add(row)
    db.commit()
    return row


def waiting_label(since: datetime | None, now: datetime | None = None) -> str:
    """'已等 25 分钟' / '已等 3 小时' / '已等 2 天' for pending rows."""
    if since is None:
        return ""
    delta = (now or datetime.utcnow()) - since
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "刚刚"
    if minutes < 60:
        return f"已等 {minutes} 分钟"
    hours = minutes // 60
    if hours < 24:
        return f"已等 {hours} 小时"
    return f"已等 {hours // 24} 天"


# Queue scan cap: grouping reads at most this many newest messages.
# The console shows a truncation note when the store holds more, so
# counts never silently pretend to cover the whole history.
CONVERSATION_SCAN_LIMIT = 2000


def list_conversations(
    db: Session,
    account_id: int | None = None,
    status: str | None = None,
    assigned_user_id: int | None = None,
) -> list[dict]:
    """Conversations grouped by (account, wa_id), newest first.

    Each entry carries the latest message, the unread count, the
    window state, the matched CRM contact/company and the
    management state (status / assignee / note flag / waiting time).
    Conversations that only exist as messages (no management row
    yet — e.g. created before the backfill) read as pending and
    unassigned. `status` / `assigned_user_id` filter on that state.
    """
    query = db.query(WhatsappMessage).order_by(
        WhatsappMessage.received_at.desc().nulls_last(),
        WhatsappMessage.id.desc(),
    )
    if account_id:
        query = query.filter(WhatsappMessage.account_id == account_id)
    conv_query = db.query(WhatsappConversation)
    if account_id:
        conv_query = conv_query.filter(
            WhatsappConversation.account_id == account_id
        )
    conversations = {
        (row.account_id, row.wa_id): row for row in conv_query.all()
    }
    # Messages are not ownership-filtered, conversations are: a
    # sales user grouping raw messages would see previews of
    # colleagues' conversations. Work out the invisible keys
    # (assigned to someone else) and drop those messages entirely.
    # No management row = unassigned pool = visible.
    from app.services.permissions import current_user_ctx

    invisible_keys = set()
    ctx = current_user_ctx()
    if ctx is not None and ctx[1] in ("sales", "readonly"):
        all_conv_query = db.query(
            WhatsappConversation.account_id,
            WhatsappConversation.wa_id,
            WhatsappConversation.assigned_user_id,
        ).execution_options(skip_ownership_filter=True)
        if account_id:
            all_conv_query = all_conv_query.filter(
                WhatsappConversation.account_id == account_id
            )
        invisible_keys = {
            (acct_id, wa)
            for acct_id, wa, assigned in all_conv_query.all()
            if assigned is not None and assigned != ctx[0]
        }
    users = {u.id: u for u in db.query(User).all()}
    now = datetime.utcnow()
    grouped: dict[tuple[int, str], dict] = {}
    for msg in query.limit(CONVERSATION_SCAN_LIMIT).all():
        key = (msg.account_id, msg.wa_id)
        if key in invisible_keys:
            continue
        entry = grouped.get(key)
        if entry is None:
            person = db.get(Person, msg.person_id) if msg.person_id else None
            company = db.get(Company, msg.company_id) if msg.company_id else None
            open_, until = window_status(db, msg.account_id, msg.wa_id)
            conv = conversations.get(key)
            entry = {
                "account_id": msg.account_id,
                "wa_id": msg.wa_id,
                "last_message": msg,
                "unread": 0,
                "person": person,
                "company": company,
                "window_open": open_,
                "window_until": until,
                "conversation": conv,
                "status": conv.status if conv else CONVERSATION_STATUS_PENDING,
                "assigned_user": (
                    users.get(conv.assigned_user_id)
                    if conv and conv.assigned_user_id
                    else None
                ),
                "has_note": bool(conv and (conv.internal_note or "").strip()),
                "last_inbound_at": conv.last_inbound_at if conv else None,
                "last_inbound_text": "",
            }
            grouped[key] = entry
        if msg.direction == MessageDirection.INCOMING:
            if not msg.is_read:
                entry["unread"] += 1
            # Fallback waiting clock for rows without a management
            # record: newest inbound message time (query is newest
            # first, so the first inbound seen wins).
            if entry["last_inbound_at"] is None:
                entry["last_inbound_at"] = msg.received_at or msg.created_at
            if not entry["last_inbound_text"]:
                entry["last_inbound_text"] = msg.body_text or ""
    entries = list(grouped.values())
    for entry in entries:
        since = entry["last_inbound_at"]
        entry["waiting_label"] = (
            waiting_label(since, now)
            if entry["status"] == CONVERSATION_STATUS_PENDING
            else ""
        )
        entry["waiting_overdue"] = bool(
            entry["status"] == CONVERSATION_STATUS_PENDING
            and since is not None
            and now - since > timedelta(hours=WAITING_ALERT_HOURS)
        )
        conv = entry["conversation"]
        entry["attention"] = attention.classify(
            status=entry["status"],
            assigned_user_id=conv.assigned_user_id if conv else None,
            current_user_id=ctx[0] if ctx else None,
            unread=entry["unread"],
            last_inbound_at=since,
            last_outbound_at=conv.last_outbound_at if conv else None,
            last_inbound_text=entry.get("last_inbound_text"),
            snoozed_until=conv.snoozed_until if conv else None,
            now=now,
        )
    if status:
        entries = [e for e in entries if e["status"] == status]
    if assigned_user_id is not None:
        entries = [
            e
            for e in entries
            if e["conversation"] is not None
            and e["conversation"].assigned_user_id == assigned_user_id
        ]
    # Snoozed rows sink below active ones; newest first within each.
    return sorted(
        entries,
        key=lambda e: (
            e["attention"]["snoozed"],
            -(e["last_message"].received_at or e["last_message"].created_at).timestamp(),
        ),
    )


# ---- Media download ----

def _safe_segment(value: str, fallback: str) -> str:
    cleaned = "".join(c for c in (value or "") if c.isalnum() or c in "-_.")
    return cleaned or fallback


def download_media_for_message(db: Session, msg: WhatsappMessage, account: WhatsappAccount) -> bool:
    """Download one inbound media message to uploads/whatsapp/.

    Best-effort: on failure the row keeps its media_id with an empty
    media_path and the chat shows a retry note. Returns True on success.
    """
    token = access_token(account)
    if not token or not msg.media_id:
        return False
    try:
        data, mime = whatsapp_api.download_media_bytes(msg.media_id, token)
    except whatsapp_api.WhatsAppApiError as e:
        msg.status_error = f"媒体下载失败：{e}"
        db.add(msg)
        db.commit()
        return False
    ext = _MIME_TO_EXT.get((mime or "").lower().split(";")[0].strip(), "bin")
    rel_dir = f"whatsapp/{account.id}/{_safe_segment(msg.wa_id, 'unknown')}"
    dest_dir = uploads_dir() / rel_dir
    dest_dir.mkdir(parents=True, exist_ok=True)
    rel_path = f"{rel_dir}/{_safe_segment(msg.provider_id or f'msg-{msg.id}', 'media')}.{ext}"
    dest = uploads_dir() / rel_path
    dest.write_bytes(data)
    os.chmod(dest, 0o644)
    msg.media_path = rel_path
    msg.media_mime = mime or msg.media_mime
    msg.status_error = ""
    db.add(msg)
    db.commit()
    return True


def whatsapp_storage_usage(db: Session) -> dict:
    """Bytes stored under uploads/whatsapp/ (DB-side sum of message
    media is not tracked, so this walks the directory)."""
    root = uploads_dir() / "whatsapp"
    total = 0
    count = 0
    if root.is_dir():
        for path in root.rglob("*"):
            if path.is_file():
                total += path.stat().st_size
                count += 1
    cap_bytes = int(float(settings.uploads_cap_gb) * 1024**3)
    return {
        "total_bytes": total,
        "total_mb": round(total / 1024**2, 1),
        "file_count": count,
        "cap_gb": float(settings.uploads_cap_gb),
        "pct": round(total / cap_bytes * 100.0, 1) if cap_bytes else 0.0,
    }


# ---- Webhook intake ----

def _ts_to_utc(value) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError):
        return None


def _find_account_by_phone_number_id(db: Session, phone_number_id: str | None):
    if not phone_number_id:
        return None
    return (
        db.query(WhatsappAccount)
        .filter(WhatsappAccount.phone_number_id == phone_number_id)
        .first()
    )


def _log_event(
    db: Session,
    account: WhatsappAccount | None,
    event_type: str,
    wamid: str,
    change: dict,
) -> WhatsappWebhookEvent:
    event = WhatsappWebhookEvent(
        account_id=account.id if account is not None else None,
        event_type=event_type,
        wamid=wamid or "",
        payload_json=json.dumps(change, ensure_ascii=False),
        processed=False,
    )
    db.add(event)
    db.commit()
    return event


_MEDIA_LABELS = {
    "image": "[图片]", "video": "[视频]", "document": "[文件]",
    "audio": "[语音]", "sticker": "[贴纸]",
}


def _param_text(param: dict) -> str:
    if not isinstance(param, dict):
        return str(param or "")
    for key in ("text", "payload"):
        if param.get(key):
            return str(param[key])
    currency = param.get("currency") or {}
    if currency:
        return f"{currency.get('code', '')} {currency.get('amount_1000', '')}".strip()
    date_time = param.get("date_time") or {}
    if date_time:
        return str(date_time.get("fallback_value") or "")
    image = param.get("image") or {}
    if image:
        return "[图片]"
    document = param.get("document") or {}
    if document:
        return "[文件]"
    video = param.get("video") or {}
    if video:
        return "[视频]"
    return ""


def extract_message_body(msg: dict) -> str:
    """Human-readable body for every inbound WhatsApp message type.

    Never returns empty: authentication/OTP template messages sent
    TO a Cloud API number arrive as type=unsupported with error
    131051 and NO content in the payload at all (verified live
    2026-12-25, ShipScout OTP) — the code cannot be recovered, so
    the bubble must explain that instead of showing blank.
    """
    msg_type = str(msg.get("type") or "unknown")
    payload = msg.get(msg_type) if isinstance(msg.get(msg_type), dict) else {}
    if msg_type == "text":
        body = str((msg.get("text") or {}).get("body") or "")
        return body or "[空文本消息]"
    if msg_type in _MEDIA_TYPES:
        return str(
            payload.get("caption") or payload.get("filename")
            or _MEDIA_LABELS.get(msg_type, f"[{msg_type}]")
        )
    if msg_type == "template":
        parts = []
        if payload.get("text"):
            parts.append(str(payload["text"]))
        for comp in payload.get("components") or []:
            if not isinstance(comp, dict):
                continue
            for param in comp.get("parameters") or []:
                text = _param_text(param)
                if text:
                    parts.append(text)
        name = str(payload.get("name") or "")
        label = " ".join(parts).strip()
        if label and name:
            return f"[模板 {name}] {label}"
        return label or (f"[模板 {name}]" if name else "[模板消息]")
    if msg_type == "button":
        return str(payload.get("text") or payload.get("payload") or "[按钮回复]")
    if msg_type == "interactive":
        itype = str(payload.get("type") or "")
        inner = payload.get(itype) if isinstance(payload.get(itype), dict) else {}
        title = str(inner.get("title") or "")
        desc = str(inner.get("description") or "")
        if title:
            return f"[选择] {title}" + (f"（{desc}）" if desc else "")
        if itype == "nfm_reply":
            return str(inner.get("body") or inner.get("response_json") or "[表单回复]")
        return f"[互动消息{(' ' + itype) if itype else ''}]"
    if msg_type == "order":
        items = payload.get("product_items") or []
        text = str(payload.get("text") or "")
        return f"[订单] {len(items)} 件商品" + (f"：{text}" if text else "")
    if msg_type == "location":
        name = str(payload.get("name") or payload.get("address") or "")
        coords = ""
        if payload.get("latitude") is not None:
            coords = f"（{payload.get('latitude')}, {payload.get('longitude')}）"
        return f"位置消息{('：' + name) if name else ''}{coords}"
    if msg_type == "contacts":
        names = []
        for contact in msg.get("contacts") or []:
            if isinstance(contact, dict):
                formatted = str((contact.get("name") or {}).get("formatted_name") or "")
                if formatted:
                    names.append(formatted)
        return "名片消息" + (f"：{'、'.join(names)}" if names else "")
    if msg_type == "reaction":
        emoji = str(payload.get("emoji") or "")
        return f"表情回应{(' ' + emoji) if emoji else ''}"
    if msg_type == "system":
        return str(payload.get("body") or payload.get("type") or "[系统消息]")
    if msg_type == "unsupported":
        return (
            "[无法显示的消息] 对方发来的验证码/模板类消息，Meta 未把内容"
            "下发到工作台（错误 131051），这里看不到验证码。"
            "请改用短信/邮箱验证码，或让对方发到手机号。"
        )
    # Generic fallback: any nested human text, else a typed label.
    for key in ("body", "text", "title", "name", "caption"):
        if payload.get(key):
            return str(payload[key])
    return f"[不支持的消息类型：{msg_type}]"


def _ingest_message(db: Session, account: WhatsappAccount, value: dict, msg: dict) -> str:
    """Store one inbound message. Returns 'stored' / 'duplicate'."""
    wamid = str(msg.get("id") or "")
    if not wamid:
        return "skipped"
    existing = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account.id,
            WhatsappMessage.provider_id == wamid,
        )
        .first()
    )
    if existing is not None:
        return "duplicate"
    wa_id = str(msg.get("from") or "")
    msg_type = str(msg.get("type") or "unknown")
    body = extract_message_body(msg)
    media_id = ""
    media_mime = ""
    if msg_type in _MEDIA_TYPES:
        media = msg.get(msg_type) or {}
        media_id = str(media.get("id") or "")
        media_mime = str(media.get("mime_type") or "")
    contacts = value.get("contacts") or []
    customer_name = ""
    for contact in contacts:
        if str(contact.get("wa_id") or "") == wa_id:
            customer_name = str((contact.get("profile") or {}).get("name") or "")
            break
    company_id, person_id = match_person_company(db, wa_id)
    received_at = _ts_to_utc(msg.get("timestamp")) or datetime.utcnow()
    row = WhatsappMessage(
        account_id=account.id,
        provider_id=wamid,
        direction=MessageDirection.INCOMING,
        wa_id=wa_id,
        customer_name=customer_name,
        body_text=body,
        msg_type=msg_type if msg_type in (
            "text", "image", "document", "audio", "video", "sticker",
            "template", "location", "contacts", "button", "interactive",
            "order", "reaction", "system", "unsupported",
        ) else "unknown",
        media_id=media_id,
        media_mime=media_mime,
        status="received",
        is_read=False,
        company_id=company_id,
        person_id=person_id,
        reply_to_provider_id=str((msg.get("context") or {}).get("id") or ""),
        received_at=received_at,
    )
    db.add(row)
    db.commit()
    # Batch C: STOP/unsubscribe keyword -> opt out on WhatsApp
    # (person/company/conversation), excluded from broadcasts.
    from app.services.opt_out import apply_opt_out, is_stop_keyword

    if is_stop_keyword(body):
        conv = get_or_create_conversation(db, account.id, wa_id)
        apply_opt_out(
            db, "whatsapp",
            person=db.get(Person, person_id) if person_id else None,
            company=db.get(Company, company_id) if company_id else None,
            conversation=conv, source="keyword",
        )
    # Management layer: a stored inbound message (re)opens the
    # conversation as pending. Duplicates return earlier and never
    # reopen — a redelivered old message is not a new customer ask.
    touch_conversation_inbound(db, account.id, wa_id, received_at)
    from app.services.attribution import parse_utm, stamp

    _utm = parse_utm(body)
    if _utm:
        _conv = get_or_create_conversation(db, account.id, wa_id)
        _changed = stamp(_conv, _utm)
        if person_id:
            _person = db.get(Person, person_id)
            if _person is not None and stamp(_person, _utm):
                db.add(_person)
                _changed = True
        if _changed:
            db.add(_conv)
            db.commit()
    if media_id:
        download_media_for_message(db, row, account)
    # Batch 3 automation (default OFF): welcome / keyword / AI /
    # handoff. Local import avoids a cycle (automation reuses this
    # module's send/window helpers); handle_inbound never raises,
    # so intake and the webhook 200 are unaffected either way.
    from app.services.whatsapp_automation import handle_inbound

    handle_inbound(db, account, row)
    return "stored"


def _apply_broadcast_recipient_status(
    db: Session, wamid: str, status: str, st: dict
) -> None:
    """Mirror a delivery receipt onto the broadcast recipient row
    (batch 2), forward-only like the message row. A failed receipt
    also drops the recipient out of the cap-spend estimate, which
    is correct: Meta bills per delivered message."""
    recipient = (
        db.query(WhatsappBroadcastRecipient)
        .filter(WhatsappBroadcastRecipient.wa_message_id == wamid)
        .first()
    )
    if recipient is None:
        return
    if status == "failed":
        if recipient.status == "read":
            return
        errors = st.get("errors") or []
        detail = ""
        if errors:
            first = errors[0] or {}
            detail = str(first.get("title") or first.get("message") or "")
        recipient.status = "failed"
        recipient.error = f"发送失败：{detail}".strip("：")[:500]
        db.add(recipient)
        db.commit()
        return
    if _STATUS_RANK[status] > _STATUS_RANK.get(recipient.status, 0):
        recipient.status = status
        db.add(recipient)
        db.commit()


def _apply_status(db: Session, account: WhatsappAccount, st: dict) -> str:
    """Apply one delivery receipt. Returns 'updated' / 'skipped'."""
    wamid = str(st.get("id") or "")
    status = str(st.get("status") or "")
    if not wamid or status not in _STATUS_RANK:
        return "skipped"
    _apply_broadcast_recipient_status(db, wamid, status, st)
    row = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account.id,
            WhatsappMessage.provider_id == wamid,
        )
        .first()
    )
    if row is None or row.direction != MessageDirection.OUTGOING:
        return "skipped"
    if status == "failed":
        if row.status == "read":
            return "skipped"
        errors = st.get("errors") or []
        detail = ""
        if errors:
            first = errors[0] or {}
            detail = str(first.get("title") or first.get("message") or "")
        row.status = "failed"
        row.status_error = f"发送失败（{st.get('status') or ''}）：{detail}".strip("：")[:500]
        db.add(row)
        db.commit()
        return "updated"
    if _STATUS_RANK[status] > _STATUS_RANK.get(row.status, 0):
        row.status = status
        db.add(row)
        db.commit()
        return "updated"
    return "skipped"


def _apply_name_update(db: Session, account: WhatsappAccount, value: dict) -> None:
    decision = str(value.get("decision") or "")
    if not decision:
        return
    account.new_name_status = decision
    if decision == "APPROVED":
        if account.new_display_name:
            account.display_name = account.new_display_name
        account.name_status = "APPROVED"
    elif decision == "REJECTED":
        reason = str(value.get("rejection_reason") or "")
        if reason:
            account.last_sync_error = f"显示名称被拒：{reason}"[:500]
    db.add(account)
    db.commit()


def _apply_template_update(db: Session, account: WhatsappAccount, value: dict) -> None:
    event = str(value.get("event") or "")
    meta_id = str(value.get("message_template_id") or "")
    name = str(value.get("message_template_name") or "")
    language = str(value.get("message_template_language") or "")
    if not event:
        return
    row = None
    if meta_id:
        row = (
            db.query(WhatsappTemplate)
            .filter(WhatsappTemplate.meta_template_id == meta_id)
            .first()
        )
    if row is None and name:
        row = (
            db.query(WhatsappTemplate)
            .filter(
                WhatsappTemplate.account_id == account.id,
                WhatsappTemplate.name == name,
                WhatsappTemplate.language == language,
            )
            .first()
        )
    if row is None:
        if not name:
            return
        row = WhatsappTemplate(
            account_id=account.id,
            meta_template_id=meta_id,
            name=name,
            language=language or "en_US",
        )
        db.add(row)
    row.status = event
    row.last_synced_at = datetime.utcnow()
    db.add(row)
    db.commit()


def process_webhook_payload(db: Session, payload: dict) -> dict:
    """Process one verified webhook POST body.

    Every change gets an audit row in whatsapp_webhook_events first;
    processing failures are recorded on the event row, never raised
    (Meta must still get its 200 — it retries for ~7 days otherwise).
    """
    stats = {"events": 0, "messages": 0, "statuses": 0, "duplicates": 0, "skipped": 0}
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        _log_event(db, None, "unknown", "", payload if isinstance(payload, dict) else {})
        stats["skipped"] += 1
        return stats
    for entry in payload.get("entry") or []:
        entry_id = str(entry.get("id") or "")
        for change in entry.get("changes") or []:
            field = str(change.get("field") or "")
            value = change.get("value") or {}
            if not isinstance(value, dict):
                value = {}
            metadata = value.get("metadata") or {}
            phone_number_id = (
                metadata.get("phone_number_id")
                or value.get("phone_number_id")
            )
            account = _find_account_by_phone_number_id(db, phone_number_id)
            if account is None and field in (
                "phone_number_name_update",
                "message_template_status_update",
            ):
                # Name/template events carry no phone_number_id: route
                # by the entry id (the WABA id) or the display number.
                if entry_id:
                    account = (
                        db.query(WhatsappAccount)
                        .filter(WhatsappAccount.waba_id == entry_id)
                        .first()
                    )
                if account is None and value.get("display_phone_number"):
                    digits = normalize_phone(str(value["display_phone_number"]))
                    if digits:
                        account = (
                            db.query(WhatsappAccount)
                            .filter(WhatsappAccount.phone_number == digits)
                            .first()
                        )
            if field == "messages":
                event_type = "message"
                wamid = ""
                messages = value.get("messages") or []
                if messages:
                    wamid = str(messages[0].get("id") or "")
                event = _log_event(db, account, event_type, wamid, change)
                stats["events"] += 1
                if account is None:
                    event.error = "未知号码（phone_number_id 未在 CRM 登记）"
                    event.processed = True
                    db.add(event)
                    db.commit()
                    stats["skipped"] += 1
                    continue
                if not account.is_active:
                    event.error = "号码已在 CRM 停用，事件仅记录"
                    event.processed = True
                    db.add(event)
                    db.commit()
                    stats["skipped"] += 1
                    continue
                try:
                    for msg in messages:
                        result = _ingest_message(db, account, value, msg)
                        if result == "stored":
                            stats["messages"] += 1
                        elif result == "duplicate":
                            stats["duplicates"] += 1
                        else:
                            stats["skipped"] += 1
                    for st in value.get("statuses") or []:
                        if _apply_status(db, account, st) == "updated":
                            stats["statuses"] += 1
                    event.processed = True
                except Exception as e:
                    event.error = str(e)[:500]
                db.add(event)
                db.commit()
            elif field == "phone_number_name_update":
                event = _log_event(db, account, "name_update", "", change)
                stats["events"] += 1
                if account is not None and account.is_active:
                    try:
                        _apply_name_update(db, account, value)
                        event.processed = True
                    except Exception as e:
                        event.error = str(e)[:500]
                else:
                    event.error = "未知号码或号码已停用"
                    event.processed = True
                db.add(event)
                db.commit()
            elif field == "message_template_status_update":
                wamid = str(value.get("message_template_id") or "")
                event = _log_event(db, account, "template_update", wamid, change)
                stats["events"] += 1
                if account is not None and account.is_active:
                    try:
                        _apply_template_update(db, account, value)
                        event.processed = True
                    except Exception as e:
                        event.error = str(e)[:500]
                else:
                    event.error = "未知号码或号码已停用"
                    event.processed = True
                db.add(event)
                db.commit()
            else:
                _log_event(db, account, "unknown", "", change)
                stats["events"] += 1
                stats["skipped"] += 1
    return stats


# ---- Status refresh (worker fallback + settings button) ----

def refresh_account_status(db: Session, account: WhatsappAccount) -> dict:
    """Pull the number's live fields + template list from Meta.

    Raises WhatsAppApiError when the token is missing or Meta errors.
    """
    token = access_token(account)
    if not token:
        raise whatsapp_api.WhatsAppApiError("号码没有保存的 System User token，请在设置页重新填写")
    info = whatsapp_api.get_phone_number(account.phone_number_id, token)
    account.display_name = str(info.get("verified_name") or account.display_name)
    account.name_status = str(info.get("name_status") or account.name_status)
    account.new_display_name = str(info.get("new_display_name") or account.new_display_name)
    account.new_name_status = str(info.get("new_name_status") or account.new_name_status)
    account.code_verification_status = str(
        info.get("code_verification_status") or account.code_verification_status
    )
    account.display_phone_number = str(
        info.get("display_phone_number") or account.display_phone_number
    )
    if info.get("status"):
        account.status = str(info["status"])
    db.add(account)
    templates = whatsapp_api.list_templates(account.waba_id, token) if account.waba_id else []
    for tpl in templates:
        name = str(tpl.get("name") or "")
        language = str(tpl.get("language") or "en_US")
        if not name:
            continue
        row = (
            db.query(WhatsappTemplate)
            .filter(
                WhatsappTemplate.account_id == account.id,
                WhatsappTemplate.name == name,
                WhatsappTemplate.language == language,
            )
            .first()
        )
        if row is None:
            row = WhatsappTemplate(
                account_id=account.id, name=name, language=language
            )
            db.add(row)
        row.meta_template_id = str(tpl.get("id") or row.meta_template_id)
        row.category = str(tpl.get("category") or row.category)
        row.components_json = json.dumps(tpl.get("components") or [], ensure_ascii=False)
        row.status = str(tpl.get("status") or row.status)
        row.quality_score = str(tpl.get("quality_score") or row.quality_score)
        row.last_synced_at = datetime.utcnow()
        db.add(row)
    account.last_sync_at = datetime.utcnow()
    account.last_sync_error = ""
    db.add(account)
    db.commit()
    return {"ok": True, "templates": len(templates)}


def cleanup_old_events(db: Session, days: int = EVENT_RETENTION_DAYS) -> int:
    """Delete webhook event rows older than `days`. Returns the count."""
    cutoff = datetime.utcnow() - timedelta(days=days)
    deleted = (
        db.query(WhatsappWebhookEvent)
        .filter(WhatsappWebhookEvent.received_at < cutoff)
        .delete()
    )
    db.commit()
    return deleted


def worker_fallback(db: Session) -> dict:
    """30-minute fallback (worker): refresh accounts with a pending
    display-name review or PENDING templates, and drop webhook
    events older than 30 days. Never raises."""
    stats = {"refreshed": 0, "failed": 0, "events_cleaned": 0}
    try:
        accounts = (
            db.query(WhatsappAccount)
            .filter(WhatsappAccount.is_active == True)  # noqa: E712
            .all()
        )
        for account in accounts:
            if not access_token(account):
                continue
            pending_name = (account.new_name_status or "").startswith("PENDING")
            pending_templates = (
                db.query(WhatsappTemplate)
                .filter(
                    WhatsappTemplate.account_id == account.id,
                    WhatsappTemplate.status == "PENDING",
                )
                .count()
            )
            if not pending_name and not pending_templates:
                continue
            try:
                refresh_account_status(db, account)
                stats["refreshed"] += 1
            except Exception as e:
                account.last_sync_error = str(e)[:500]
                db.add(account)
                db.commit()
                stats["failed"] += 1
        stats["events_cleaned"] = cleanup_old_events(db)
    except Exception as e:
        print(f"[worker] whatsapp fallback failed: {e}", flush=True)
    return stats
