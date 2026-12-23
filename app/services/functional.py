"""Functional batch services: notifications, undo, soft-delete filter.

Soft-deleted companies/people/opportunities disappear from every ORM
SELECT via loader criteria (same mechanism as site/ownership filters);
db.get still sees the row so undo can restore it. Pass execution
option skip_soft_delete_filter to bypass (admin recycle checks).
"""

import json
import secrets
from datetime import date, datetime, timedelta

from sqlalchemy import event
from sqlalchemy.orm import Session, with_loader_criteria

from app.models.functional import Notification, UndoAction

_SOFT_MODELS = []


def _load_soft():
    if not _SOFT_MODELS:
        from app import models as m

        _SOFT_MODELS.extend([m.Company, m.Person, m.Opportunity])
    return _SOFT_MODELS


@event.listens_for(Session, "do_orm_execute")
def _soft_delete_filter(execute_state):
    if not execute_state.is_select:
        return
    if execute_state.execution_options.get("skip_soft_delete_filter"):
        return
    for model in _load_soft():
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(
                model, model.deleted_at.is_(None), include_aliases=True
            )
        )


def notify(db, user_id, kind, title, body="", url="", dedupe_key="", site_id=1):
    """Create a notification; dedupe_key makes repeat scans idempotent."""
    if not user_id:
        return None
    if dedupe_key:
        existing = (
            db.query(Notification)
            .filter(Notification.user_id == user_id,
                    Notification.dedupe_key == dedupe_key)
            .first()
        )
        if existing:
            return existing
    row = Notification(
        site_id=site_id or 1, user_id=user_id, kind=kind, title=title[:255],
        body=body, url=url, dedupe_key=dedupe_key,
    )
    db.add(row)
    db.commit()
    return row


def notify_users(db, user_ids, kind, title, body="", url="", dedupe_prefix=""):
    for uid in dict.fromkeys(user_ids or []):
        if uid:
            notify(db, uid, kind, title, body, url,
                   dedupe_key=f"{dedupe_prefix}:{uid}" if dedupe_prefix else "")


KIND_LABELS = {
    "task_due": "任务到期",
    "quote_request": "待审核报价",
    "message": "客户消息",
    "mention": "有人@你",
    "internal_chat": "内部消息",
    "assignment": "分配",
}


def kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind or "", kind or "通知")


# Per-user scan throttle: the bell polls every minute; a full scan
# per poll per user is wasted work. One scan per user per 5 minutes
# is plenty (dedupe keys make repeats idempotent anyway).
SCAN_THROTTLE_SECONDS = 300
_last_scan_at: dict[int, datetime] = {}


def scan_notifications(db, user, force: bool = False) -> bool:
    """Lazy event scan: inquiries/quote requests pending, tasks due,
    unread assigned conversations. Deduped and throttled per user
    (5 minutes) so bell polling stays cheap. Queries run under
    site+ownership filters of the request. Returns True when a
    scan actually ran."""
    if user is None:
        return False
    now = datetime.utcnow()
    if not force:
        last = _last_scan_at.get(user.id)
        if last is not None and (now - last).total_seconds() < SCAN_THROTTLE_SECONDS:
            return False
    _last_scan_at[user.id] = now
    from app.models import (
        MessengerConversation, QuoteRequest, Task, User,
        WebChatConversation, WhatsappConversation,
    )
    from app.models.task import TaskStatus

    try:
        today = date.today()
        # Task due / overdue (own tasks; admin/manager see all open due)
        q = db.query(Task).filter(
            Task.status == TaskStatus.OPEN, Task.due_date.isnot(None),
            Task.due_date <= today,
        )
        if user.sees_own_only:
            q = q.filter(Task.owner_user_id == user.id)
        for task in q.order_by(Task.due_date).limit(20).all():
            notify(db, user.id, "task_due", f"任务到期：{task.title}",
                   f"截止 {task.due_date}", "/tasks",
                   dedupe_key=f"task:{task.id}:{task.due_date}")
        # Pending quote requests (assigned to me or pool; managers all)
        q = db.query(QuoteRequest).filter(QuoteRequest.status == "pending")
        for qr in q.order_by(QuoteRequest.id.desc()).limit(20).all():
            if user.sees_own_only and qr.owner_user_id not in (None, user.id):
                continue
            notify(db, user.id, "quote_request",
                   f"待审核报价：{qr.product_name or qr.email}",
                   qr.email or "", f"/quote-requests/{qr.id}",
                   dedupe_key=f"qr:{qr.id}")
        # Unread conversations assigned to me / pool
        for model, label, url in (
            (WhatsappConversation, "WhatsApp", "/whatsapp"),
            (MessengerConversation, "Messenger", "/messenger"),
            (WebChatConversation, "网站聊天", "/web-chat"),
        ):
            order_col = getattr(
                model, "last_inbound_at", None
            ) or model.last_visitor_at
            rows = (db.query(model)
                    .order_by(order_col.desc().nulls_last(), model.id.desc())
                    .limit(50).all())
            for conv in rows:
                assigned = getattr(conv, "assigned_user_id", None)
                if user.sees_own_only and assigned not in (None, user.id):
                    continue
                last_in = getattr(conv, "last_inbound_at", None) or getattr(
                    conv, "last_visitor_at", None)
                status = getattr(conv, "status", "") or getattr(
                    conv, "mgmt_status", "")
                if status == "done" or not last_in:
                    continue
                last_out = getattr(conv, "last_outbound_at", None)
                if last_out and last_out >= last_in:
                    continue
                notify(db, user.id, "message", f"{label} 待回复",
                       "有客户消息等待回复", url,
                       dedupe_key=f"conv:{model.__tablename__}:{conv.id}:{last_in.isoformat()}")
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return False
    return True


def make_undo(db, user, kind, payload, label, seconds=30):
    token = secrets.token_urlsafe(24)
    db.add(UndoAction(
        token=token, user_id=user.id, kind=kind,
        payload_json=json.dumps(payload), label=label,
        expires_at=datetime.utcnow() + timedelta(seconds=seconds),
    ))
    db.commit()
    return token


def apply_undo(db, user, token):
    """Inverse operation for a stored undo token. Returns label or None."""
    row = db.query(UndoAction).filter(UndoAction.token == token).first()
    if row is None or row.user_id != user.id or row.used_at is not None:
        return None
    if row.expires_at < datetime.utcnow():
        return None
    payload = json.loads(row.payload_json or "{}")
    from app import models as m

    kind = row.kind
    if kind == "soft_delete":
        model = {"companies": m.Company, "people": m.Person,
                 "opportunities": m.Opportunity}[payload["entity"]]
        for rid in payload["ids"]:
            obj = (db.query(model).execution_options(skip_soft_delete_filter=True)
                   .filter(model.id == rid).first())
            if obj is not None:
                obj.deleted_at = None
    elif kind == "mail_mark_read":
        for mid in payload["ids"]:
            msg = db.get(m.Message, mid)
            if msg is not None:
                msg.is_read = False
    elif kind == "bulk_assign":
        model = {"companies": m.Company, "people": m.Person,
                 "opportunities": m.Opportunity}[payload["entity"]]
        for rid, prev in payload["previous"].items():
            obj = (db.query(model).execution_options(skip_soft_delete_filter=True)
                   .filter(model.id == int(rid)).first())
            if obj is not None:
                obj.owner_user_id = prev
    elif kind == "bulk_tag":
        model = m.CustomerTag
        for rid in payload["tag_ids"]:
            tag = db.get(model, rid)
            if tag is not None:
                db.delete(tag)
    else:
        return None
    row.used_at = datetime.utcnow()
    db.commit()
    return row.label
