"""Messenger webhook intake + conversation management + sending.

Mirrors app/services/whatsapp_sync.py. Webhook delivery is
at-least-once: every message is deduped by (account, mid), and
delivery/read receipts only move an outgoing row forward.

Payload shape (object="page"):
  entry[]: {id: <page_id>, time, messaging[]: [event, …]}
  event: {sender:{id}, recipient:{id}, timestamp (ms),
          message:{mid, text, attachments, is_echo, …} |
          delivery:{mids, watermark} | read:{watermark} |
          postback:{title, payload} | …}

All datetimes are stored naive UTC, like the rest of the app.
"""

import json
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models import Company, Person, User
from app.models.messenger import (
    CONVERSATION_STATUS_DONE,
    CONVERSATION_STATUS_FOLLOWING,
    CONVERSATION_STATUS_PENDING,
    DIRECTION_INCOMING,
    DIRECTION_OUTGOING,
    MessengerAccount,
    MessengerConversation,
    MessengerMessage,
    MessengerWebhookEvent,
)
from app.services import app_settings, attention, messenger_api
from app.services.crypto import decrypt_str, encrypt_str
from app.services.whatsapp_sync import WAITING_ALERT_HOURS, waiting_label

WINDOW_HOURS = 24

# Outgoing status order. A receipt only moves the row forward; a
# "failed" row is never overwritten by a late receipt.
_STATUS_RANK = {"sent": 1, "delivered": 2, "read": 3, "failed": 4}


# ---- Credentials ----

def get_credentials(account: MessengerAccount) -> dict:
    if not account.credentials_encrypted:
        return {}
    try:
        return json.loads(decrypt_str(account.credentials_encrypted))
    except (ValueError, TypeError):
        return {}


def save_credentials(
    db: Session, account: MessengerAccount, creds: dict
) -> None:
    account.credentials_encrypted = encrypt_str(json.dumps(creds))
    db.add(account)


def access_token(account: MessengerAccount) -> str:
    return (get_credentials(account).get("access_token") or "").strip()


def masked_token(account: MessengerAccount) -> str:
    """Masked display of the stored Page token (last 4)."""
    return app_settings.mask_key(access_token(account))


# ---- Webhook verify token (app_settings, encrypted) ----
#
# The owner pastes this value into the Meta app's Messenger webhook
# setup, so the admin accounts page shows it in full (admin-only
# page) — but at rest it is Fernet-encrypted like every other
# secret, and it is never rendered anywhere else.

VERIFY_TOKEN_SETTING_KEY = "messenger_verify_token"


def get_verify_token(db: Session) -> str:
    encrypted = app_settings.get_setting(db, VERIFY_TOKEN_SETTING_KEY).strip()
    if not encrypted:
        return ""
    try:
        return decrypt_str(encrypted).strip()
    except (ValueError, TypeError):
        return ""


def ensure_verify_token(db: Session) -> str:
    """The stored verify token, generating + storing one on first
    use so the accounts page always has a value to paste into Meta."""
    token = get_verify_token(db)
    if not token:
        token = secrets.token_urlsafe(32)
        app_settings.set_setting(
            db, VERIFY_TOKEN_SETTING_KEY, encrypt_str(token)
        )
        db.commit()
    return token


def regenerate_verify_token(db: Session) -> str:
    """Replace the verify token (Meta must be updated to match, or
    webhook verification starts failing)."""
    token = secrets.token_urlsafe(32)
    app_settings.set_setting(db, VERIFY_TOKEN_SETTING_KEY, encrypt_str(token))
    db.commit()
    return token


# ---- 24h window ----

def window_status(
    db: Session, account_id: int, psid: str
) -> tuple[bool, datetime | None]:
    """(is_open, window_until). The standard messaging window opens
    on the customer's latest incoming message and lasts 24 hours;
    each new incoming message resets it."""
    conv = (
        db.query(MessengerConversation)
        .filter(
            MessengerConversation.account_id == account_id,
            MessengerConversation.psid == psid,
        )
        .first()
    )
    last_inbound = conv.last_inbound_at if conv else None
    if last_inbound is None:
        last = (
            db.query(MessengerMessage)
            .filter(
                MessengerMessage.account_id == account_id,
                MessengerMessage.psid == psid,
                MessengerMessage.direction == DIRECTION_INCOMING,
            )
            .order_by(
                MessengerMessage.sent_at.desc().nulls_last(),
                MessengerMessage.id.desc(),
            )
            .first()
        )
        last_inbound = (last.sent_at or last.created_at) if last else None
    if last_inbound is None:
        return False, None
    until = last_inbound + timedelta(hours=WINDOW_HOURS)
    return datetime.utcnow() < until, until


# ---- Conversations ----

def find_conversation(db: Session, account_id: int, psid: str):
    """Existing row regardless of ownership filtering (see WhatsApp
    find_conversation: avoids unique-constraint crashes when the row
    is assigned to another salesperson)."""
    return (
        db.query(MessengerConversation)
        .execution_options(skip_ownership_filter=True)
        .filter(
            MessengerConversation.account_id == account_id,
            MessengerConversation.psid == psid,
        )
        .first()
    )


def conversation_visible_to(db: Session, account_id: int, psid: str, user) -> bool:
    """Sales/readonly only see own + unassigned conversations."""
    if user is None or not getattr(user, "sees_own_only", False):
        return True
    row = find_conversation(db, account_id, psid)
    if row is None:
        return True
    return row.assigned_user_id is None or row.assigned_user_id == user.id


def get_or_create_conversation(
    db: Session, account_id: int, psid: str
) -> MessengerConversation:
    """The management row for (account, psid), created on first use.
    Commits when it creates the row (same pattern as WhatsApp). The
    lookup bypasses ownership filtering; user-facing callers check
    conversation_visible_to() first."""
    from sqlalchemy.exc import IntegrityError

    row = find_conversation(db, account_id, psid)
    if row is None:
        acct = db.get(MessengerAccount, account_id)
        row = MessengerConversation(
            account_id=account_id, psid=psid,
            site_id=getattr(acct, "site_id", 1) or 1,
        )
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            row = find_conversation(db, account_id, psid)
            if row is None:
                raise
            return row
        db.refresh(row)
    return row


def touch_conversation_inbound(
    db: Session,
    account_id: int,
    psid: str,
    at: datetime | None = None,
    count_unread: bool = True,
) -> MessengerConversation:
    """A customer message arrived: (re)open as pending.

    A done conversation reopens too. last_inbound_at only moves
    forward (redelivery of an older message must not rewind the
    waiting clock or the 24h window)."""
    row = get_or_create_conversation(db, account_id, psid)
    if not row.assigned_user_id:
        from app.services.permissions import auto_assign
        auto_assign(db, row)
    when = at or datetime.utcnow()
    row.status = CONVERSATION_STATUS_PENDING
    if row.last_inbound_at is None or when > row.last_inbound_at:
        row.last_inbound_at = when
    if count_unread:
        row.unread_count = (row.unread_count or 0) + 1
    row.updated_at = datetime.utcnow()
    db.add(row)
    db.commit()
    return row


def touch_conversation_outbound(
    db: Session, account_id: int, psid: str, at: datetime | None = None
) -> MessengerConversation:
    """We replied: a pending conversation becomes following.
    Following/done are left alone (only the customer reopens)."""
    row = get_or_create_conversation(db, account_id, psid)
    when = at or datetime.utcnow()
    if row.status == CONVERSATION_STATUS_PENDING:
        row.status = CONVERSATION_STATUS_FOLLOWING
    if row.last_outbound_at is None or when > row.last_outbound_at:
        row.last_outbound_at = when
    row.updated_at = datetime.utcnow()
    db.add(row)
    db.commit()
    return row


def mark_conversation_read(
    db: Session, account_id: int, psid: str
) -> MessengerConversation:
    """Opening the conversation clears its unread counter and flags."""
    row = get_or_create_conversation(db, account_id, psid)
    unread = (
        db.query(MessengerMessage)
        .filter(
            MessengerMessage.account_id == account_id,
            MessengerMessage.psid == psid,
            MessengerMessage.direction == DIRECTION_INCOMING,
            MessengerMessage.is_read == False,  # noqa: E712
        )
        .all()
    )
    for msg in unread:
        msg.is_read = True
        db.add(msg)
    if row.unread_count:
        row.unread_count = 0
        db.add(row)
    db.commit()
    return row


def list_conversations(
    db: Session, account_id: int | None = None
) -> list[dict]:
    """Conversations newest first, with last message + management
    state (mirrors whatsapp_sync.list_conversations, but keyed on
    the conversation rows since Messenger has no phone matching)."""
    conv_query = db.query(MessengerConversation)
    if account_id:
        conv_query = conv_query.filter(
            MessengerConversation.account_id == account_id
        )
    users = {u.id: u for u in db.query(User).all()}
    now = datetime.utcnow()
    entries = []
    for conv in conv_query.all():
        last_message = (
            db.query(MessengerMessage)
            .filter(MessengerMessage.conversation_id == conv.id)
            .order_by(
                MessengerMessage.sent_at.desc().nulls_last(),
                MessengerMessage.id.desc(),
            )
            .first()
        )
        if last_message is None:
            continue
        person = db.get(Person, conv.person_id) if conv.person_id else None
        company = db.get(Company, conv.company_id) if conv.company_id else None
        open_, until = window_status(db, conv.account_id, conv.psid)
        since = conv.last_inbound_at
        entries.append(
            {
                "account_id": conv.account_id,
                "psid": conv.psid,
                "conversation": conv,
                "last_message": last_message,
                "unread": conv.unread_count or 0,
                "person": person,
                "company": company,
                "customer_name": (
                    person.name if person else (conv.customer_name or "")
                ),
                "status": conv.status,
                "assigned_user": (
                    users.get(conv.assigned_user_id)
                    if conv.assigned_user_id
                    else None
                ),
                "has_note": bool((conv.internal_note or "").strip()),
                "window_open": open_,
                "window_until": until,
                "last_inbound_at": since,
                "waiting_label": (
                    waiting_label(since, now)
                    if conv.status == CONVERSATION_STATUS_PENDING
                    else ""
                ),
                "waiting_overdue": bool(
                    conv.status == CONVERSATION_STATUS_PENDING
                    and since is not None
                    and now - since > timedelta(hours=WAITING_ALERT_HOURS)
                ),
                "attention": attention.classify(
                    status=conv.status,
                    assigned_user_id=conv.assigned_user_id,
                    unread=conv.unread_count or 0,
                    last_inbound_at=since,
                    last_outbound_at=conv.last_outbound_at,
                    last_inbound_text=(
                        last_message.body_text
                        if last_message.direction == DIRECTION_INCOMING
                        else ""
                    ),
                    snoozed_until=conv.snoozed_until,
                    now=now,
                ),
            }
        )
    return sorted(
        entries,
        key=lambda e: (
            e["attention"]["snoozed"],
            -(e["last_message"].sent_at or e["last_message"].created_at).timestamp(),
        ),
    )


# ---- Sending ----

class WindowClosedError(Exception):
    """The 24h standard messaging window is closed; RESPONSE sends
    are blocked locally instead of bouncing off Meta."""


def send_text_message(
    db: Session, account: MessengerAccount, psid: str, body: str
) -> MessengerMessage:
    """Send a free-form reply inside the 24h window and record it.

    Raises WindowClosedError outside the window (clear message for
    the UI), MessengerApiError on Meta/network failure. On success
    a pending conversation becomes following.
    """
    body = (body or "").strip()
    if not body:
        raise messenger_api.MessengerApiError("消息内容不能为空")
    token = access_token(account)
    if not token:
        raise messenger_api.MessengerApiError(
            "这个主页没有保存 Page 访问令牌，请先在主页设置页填写。"
        )
    open_, _until = window_status(db, account.id, psid)
    if not open_:
        raise WindowClosedError(
            "24 小时回复窗口已关闭：客户超过 24 小时没发消息，"
            "Messenger 不允许再发自由文本。等客户再发消息后窗口会重新开启。"
        )
    mid = messenger_api.send_text(token, psid, body)
    conv = get_or_create_conversation(db, account.id, psid)
    now = datetime.utcnow()
    msg = MessengerMessage(
        account_id=account.id,
        conversation_id=conv.id,
        mid=mid or None,
        direction=DIRECTION_OUTGOING,
        psid=psid,
        body_text=body,
        status="sent",
        is_read=True,
        sent_at=now,
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)
    touch_conversation_outbound(db, account.id, psid, at=now)
    return msg


# ---- Webhook intake ----

def _ts_to_utc(value) -> datetime | None:
    """Meta event timestamp (milliseconds) -> naive UTC."""
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).replace(
        tzinfo=None
    )


def _find_account(db: Session, page_id: str | None) -> MessengerAccount | None:
    if not page_id:
        return None
    return (
        db.query(MessengerAccount)
        .filter(MessengerAccount.page_id == str(page_id))
        .first()
    )


def _log_event(
    db: Session,
    account: MessengerAccount | None,
    event_type: str,
    mid: str,
    event: dict,
) -> MessengerWebhookEvent:
    row = MessengerWebhookEvent(
        account_id=account.id if account else None,
        event_type=event_type,
        mid=mid or "",
        payload_json=json.dumps(event, ensure_ascii=False)[:20000],
        processed=False,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _attachment_summary(attachments: list) -> str:
    """Short placeholder text for an attachment-only message."""
    labels = {
        "image": "[图片]",
        "video": "[视频]",
        "audio": "[语音]",
        "file": "[文件]",
        "sticker": "[贴纸]",
        "location": "[位置]",
        "fallback": "[链接]",
    }
    parts = [
        labels.get(str((a or {}).get("type") or ""), "[附件]")
        for a in attachments
        if isinstance(a, dict)
    ]
    return " ".join(parts)


def _ingest_message(
    db: Session, account: MessengerAccount, event: dict
) -> str:
    """Store one message/echo event. Returns a short outcome tag."""
    message = event.get("message") or {}
    mid = str(message.get("mid") or "")
    is_echo = bool(message.get("is_echo"))
    sender_id = str((event.get("sender") or {}).get("id") or "")
    recipient_id = str((event.get("recipient") or {}).get("id") or "")
    # For echoes the Page is the sender and the customer is the
    # recipient; for customer messages it is the other way round.
    psid = recipient_id if is_echo else sender_id
    if not psid or psid == account.page_id:
        return "ignored"
    if mid:
        existing = (
            db.query(MessengerMessage)
            .filter(
                MessengerMessage.account_id == account.id,
                MessengerMessage.mid == mid,
            )
            .first()
        )
        if existing is not None:
            return "duplicate"
    attachments = message.get("attachments") or []
    if not isinstance(attachments, list):
        attachments = []
    body = str(message.get("text") or "")
    if not body and attachments:
        body = _attachment_summary(attachments)
    sent_at = _ts_to_utc(event.get("timestamp")) or datetime.utcnow()
    conv = get_or_create_conversation(db, account.id, psid)
    msg = MessengerMessage(
        account_id=account.id,
        conversation_id=conv.id,
        mid=mid or None,
        direction=DIRECTION_OUTGOING if is_echo else DIRECTION_INCOMING,
        psid=psid,
        body_text=body,
        attachments_json=json.dumps(attachments, ensure_ascii=False),
        is_echo=is_echo,
        status="sent" if is_echo else "received",
        is_read=is_echo,
        sent_at=sent_at,
    )
    db.add(msg)
    db.commit()
    if is_echo:
        # Page-sent (Facebook app / Business Suite): record it and
        # move pending -> following, but never count it as customer
        # activity — it must not reopen or extend the window.
        touch_conversation_outbound(db, account.id, psid, at=sent_at)
        return "echo"
    # Batch C: STOP/unsubscribe keyword -> opt out on Messenger.
    from app.services.opt_out import apply_opt_out, is_stop_keyword

    if is_stop_keyword(body):
        from app.models import Company, Person

        apply_opt_out(
            db, "messenger",
            person=db.get(Person, conv.person_id) if conv.person_id else None,
            company=db.get(Company, conv.company_id) if conv.company_id else None,
            conversation=conv, source="keyword",
        )
    touch_conversation_inbound(db, account.id, psid, at=sent_at)
    return "message"


def _apply_receipt(
    db: Session, account: MessengerAccount, event: dict, kind: str
) -> str:
    """delivery/read receipts: flag outgoing rows, forward only.

    delivery carries explicit mids; read carries a watermark —
    everything sent at or before it counts as read."""
    psid = str((event.get("sender") or {}).get("id") or "")
    receipt = event.get(kind) or {}
    watermark = _ts_to_utc(receipt.get("watermark")) or _ts_to_utc(
        event.get("timestamp")
    )
    query = db.query(MessengerMessage).filter(
        MessengerMessage.account_id == account.id,
        MessengerMessage.direction == DIRECTION_OUTGOING,
    )
    if psid:
        query = query.filter(MessengerMessage.psid == psid)
    mids = receipt.get("mids") or []
    if kind == "delivery" and mids:
        rows = query.filter(
            MessengerMessage.mid.in_([str(m) for m in mids])
        ).all()
    elif watermark is not None:
        rows = query.filter(
            MessengerMessage.sent_at.isnot(None),
            MessengerMessage.sent_at <= watermark,
        ).all()
    else:
        return "ignored"
    # Webhook event names vs stored status names.
    new_status = "delivered" if kind == "delivery" else "read"
    changed = 0
    for msg in rows:
        if _STATUS_RANK.get(msg.status, 0) >= _STATUS_RANK[new_status]:
            continue
        msg.status = new_status
        if kind == "delivery" and msg.delivered_at is None:
            msg.delivered_at = watermark or datetime.utcnow()
        if kind == "read":
            if msg.delivered_at is None:
                msg.delivered_at = watermark or datetime.utcnow()
            if msg.read_at is None:
                msg.read_at = watermark or datetime.utcnow()
        db.add(msg)
        changed += 1
    if changed:
        db.commit()
    return kind


def _event_type(event: dict) -> tuple[str, str]:
    message = event.get("message") or {}
    if message:
        return ("echo" if message.get("is_echo") else "message"), str(
            message.get("mid") or ""
        )
    if event.get("delivery"):
        return "delivery", ""
    if event.get("read"):
        return "read", ""
    if event.get("postback"):
        return "postback", str(
            (event.get("postback") or {}).get("mid") or ""
        )
    return "unknown", ""


def process_webhook_payload(db: Session, payload: dict) -> dict:
    """Process one verified webhook POST body.

    Every messaging event is stored raw first (fast 200 + audit),
    then applied. Unknown Pages and inactive accounts are logged
    but not processed. Returns outcome counts for logging/tests.
    """
    counts = {
        "message": 0,
        "echo": 0,
        "duplicate": 0,
        "delivery": 0,
        "read": 0,
        "ignored": 0,
        "unknown": 0,
    }
    if not isinstance(payload, dict) or payload.get("object") != "page":
        counts["ignored"] += 1
        return counts
    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        account = _find_account(db, entry.get("id"))
        for event in entry.get("messaging") or []:
            if not isinstance(event, dict):
                continue
            event_type, mid = _event_type(event)
            row = _log_event(db, account, event_type, mid, event)
            if account is None or not account.is_active:
                row.error = (
                    "unknown page" if account is None else "account inactive"
                )
                db.add(row)
                db.commit()
                counts["ignored"] += 1
                continue
            try:
                if event_type in ("message", "echo"):
                    outcome = _ingest_message(db, account, event)
                elif event_type in ("delivery", "read"):
                    outcome = _apply_receipt(db, account, event, event_type)
                elif event_type == "postback":
                    # A Get Started / button tap counts as customer
                    # activity: it opens the 24h window.
                    psid = str((event.get("sender") or {}).get("id") or "")
                    if psid and psid != account.page_id:
                        touch_conversation_inbound(
                            db,
                            account.id,
                            psid,
                            at=_ts_to_utc(event.get("timestamp")),
                            count_unread=False,
                        )
                        outcome = "message"
                    else:
                        outcome = "ignored"
                else:
                    outcome = "unknown"
                row.processed = True
            except Exception as exc:  # keep the raw event, mark error
                db.rollback()
                row = db.get(MessengerWebhookEvent, row.id)
                if row is not None:
                    row.error = f"{exc.__class__.__name__}: {exc}"[:500]
                    db.add(row)
                    db.commit()
                outcome = "ignored"
            else:
                db.add(row)
                db.commit()
            counts[outcome] = counts.get(outcome, 0) + 1
    return counts


# ---- Connection test (owner-triggered) ----

def test_connection(db: Session, account: MessengerAccount) -> dict:
    """GET the Page with its token; refresh page_name + sync state.
    Raises MessengerApiError on failure (state recorded either way)."""
    token = access_token(account)
    if not token:
        raise messenger_api.MessengerApiError(
            "这个主页没有保存 Page 访问令牌，请先填写。"
        )
    try:
        info = messenger_api.get_page_info(account.page_id, token)
    except messenger_api.MessengerApiError as exc:
        account.last_sync_error = str(exc)[:500]
        db.add(account)
        db.commit()
        raise
    name = str(info.get("name") or "").strip()
    if name:
        account.page_name = name
    account.last_sync_at = datetime.utcnow()
    account.last_sync_error = ""
    db.add(account)
    db.commit()
    return info
