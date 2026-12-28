"""Aggregated timelines (workbench batch4).

One builder feeds the opportunity detail timeline and the contact
detail cross-channel timeline. Events come from real rows only:
stage changes (audit log, recorded from batch4 on; before that only
the latest stage_changed_at exists and is labelled as such), quotes,
samples, tasks, notes, and the four channels + QR small-account
messages matched by company/person. Nothing is invented: a channel
with no linked rows contributes no events.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.audit import AuditLog
from app.models.mail import Message, MessageDirection
from app.models.messenger import MessengerConversation, MessengerMessage
from app.models.note import Note
from app.models.opportunity import Opportunity
from app.models.quote import Quote
from app.models.sample import Sample
from app.models.task import Task
from app.models.web_chat import WebChatConversation, WebChatMessage
from app.models.whatsapp import WhatsappMessage
from app.models.whatsapp_qr import WhatsappQrConversation, WhatsappQrMessage

PAGE_SIZE = 20
# Per-source fetch cap before merging; the merged total is reported
# as "共 N 条" only when no source hit the cap, otherwise the page
# says 仅聚合最近 … 明示截断 instead of silently dropping history.
_SOURCE_CAP = 200


def _snippet(text: str | None, limit: int = 120) -> str:
    text = " ".join((text or "").split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _channel_events(db: Session, company_id, person_id, person_email="",
                    person_phone=""):
    """Mail / WhatsApp official / Messenger / web chat / QR events
    for a company and/or person. Returns (events, truncated)."""
    events: list[dict] = []
    truncated = False

    def _add(rows, make):
        nonlocal truncated
        if len(rows) >= _SOURCE_CAP:
            truncated = True
        for row in rows:
            event = make(row)
            if event and event["at"]:
                events.append(event)

    mail_conds = []
    if company_id:
        mail_conds.append(Message.company_id == company_id)
    if person_id:
        mail_conds.append(Message.person_id == person_id)
        if person_email:
            like = f"%{person_email}%"
            mail_conds.append(Message.sender.ilike(like))
            mail_conds.append(Message.recipients.ilike(like))
    if mail_conds:
        _add(
            db.query(Message)
            .filter(or_(*mail_conds), Message.is_deleted == False)  # noqa: E712
            .order_by(Message.received_at.desc().nulls_last(),
                      Message.id.desc())
            .limit(_SOURCE_CAP)
            .all(),
            lambda m: {
                "kind": "mail", "label": "邮件",
                "at": m.received_at or m.created_at,
                "who": "客户" if m.direction == MessageDirection.INCOMING
                else "我方",
                "text": _snippet(m.subject or m.body_text),
                "url": f"/mail/{m.id}",
            },
        )

    wa_conds = []
    if company_id:
        wa_conds.append(WhatsappMessage.company_id == company_id)
    if person_id:
        wa_conds.append(WhatsappMessage.person_id == person_id)
    if wa_conds:
        _add(
            db.query(WhatsappMessage)
            .filter(or_(*wa_conds))
            .order_by(
                func.coalesce(WhatsappMessage.received_at,
                              WhatsappMessage.created_at).desc(),
                WhatsappMessage.id.desc())
            .limit(_SOURCE_CAP)
            .all(),
            lambda m: {
                "kind": "whatsapp", "label": "WhatsApp官方",
                "at": m.received_at or m.created_at,
                "who": "客户" if m.direction == MessageDirection.INCOMING
                else "我方",
                "text": _snippet(m.body_text),
                "url": f"/whatsapp/{m.account_id}/{m.wa_id}",
            },
        )

    conv_conds = []
    if company_id:
        conv_conds.append(MessengerConversation.company_id == company_id)
    if person_id:
        conv_conds.append(MessengerConversation.person_id == person_id)
    if conv_conds:
        conv_ids = [
            c.id for c in db.query(MessengerConversation)
            .filter(or_(*conv_conds)).all()
        ]
        if conv_ids:
            _add(
                db.query(MessengerMessage)
                .filter(MessengerMessage.conversation_id.in_(conv_ids))
                .order_by(
                    func.coalesce(MessengerMessage.sent_at,
                                  MessengerMessage.created_at).desc(),
                    MessengerMessage.id.desc())
                .limit(_SOURCE_CAP)
                .all(),
                lambda m: {
                    "kind": "messenger", "label": "Messenger",
                    "at": m.sent_at or m.created_at,
                    "who": "客户" if m.direction == "incoming" else "我方",
                    "text": _snippet(m.body_text),
                    "url": f"/messenger/{m.account_id}/{m.psid}",
                },
            )

    web_conds = []
    if company_id:
        web_conds.append(WebChatConversation.company_id == company_id)
    if person_id:
        web_conds.append(WebChatConversation.person_id == person_id)
        if person_email:
            web_conds.append(
                func.lower(WebChatConversation.visitor_email)
                == person_email.lower())
    if web_conds:
        conv_ids = [
            c.id for c in db.query(WebChatConversation)
            .filter(or_(*web_conds)).all()
        ]
        if conv_ids:
            _add(
                db.query(WebChatMessage)
                .filter(WebChatMessage.conversation_id.in_(conv_ids))
                .order_by(WebChatMessage.created_at.desc(),
                          WebChatMessage.id.desc())
                .limit(_SOURCE_CAP)
                .all(),
                lambda m: {
                    "kind": "webchat", "label": "网站聊天",
                    "at": m.created_at,
                    "who": "客户" if m.sender == "visitor" else "我方",
                    "text": _snippet(m.body),
                    "url": f"/web-chat/{m.conversation_id}",
                },
            )

    # QR small-account messages match by peer phone (no company /
    # person FK on that channel); only when we know the number.
    digits = "".join(ch for ch in (person_phone or "") if ch.isdigit())
    if digits:
        conv_ids = [
            c.id for c in db.query(WhatsappQrConversation)
            .filter(WhatsappQrConversation.peer_phone == digits).all()
        ]
        if conv_ids:
            _add(
                db.query(WhatsappQrMessage)
                .filter(WhatsappQrMessage.conversation_id.in_(conv_ids))
                .order_by(WhatsappQrMessage.created_at.desc(),
                          WhatsappQrMessage.id.desc())
                .limit(_SOURCE_CAP)
                .all(),
                lambda m: {
                    "kind": "whatsapp_qr", "label": "扫码小号",
                    "at": m.created_at,
                    "who": "客户" if m.direction == "incoming" else "我方",
                    "text": _snippet(m.body_zh or m.body_text),
                    "url": "/whatsapp-qr",
                },
            )
    return events, truncated


def _paginate(events: list[dict], page: int, truncated: bool) -> dict:
    events = [e for e in events if e.get("at")]
    events.sort(key=lambda e: e["at"], reverse=True)
    total = len(events)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page or 1), total_pages)
    start = (page - 1) * PAGE_SIZE
    return {
        "events": events[start:start + PAGE_SIZE],
        "total": total,
        "page": page,
        "total_pages": total_pages,
        "has_prev": page > 1,
        "has_next": page < total_pages,
        "truncated": truncated,
        "source_cap": _SOURCE_CAP,
    }


def opportunity_timeline(db: Session, opp: Opportunity, page: int = 1) -> dict:
    """Stage / quote / sample / task / note / channel events for one
    deal, newest first, 20 per page."""
    events: list[dict] = [{
        "kind": "created", "label": "商机创建", "at": opp.created_at,
        "who": "", "text": opp.title, "url": "",
    }]
    stage_logs = (
        db.query(AuditLog)
        .filter(AuditLog.entity == "opportunity",
                AuditLog.entity_id == opp.id,
                AuditLog.action == "stage_change")
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(_SOURCE_CAP)
        .all()
    )
    for log in stage_logs:
        events.append({
            "kind": "stage", "label": "阶段变更", "at": log.created_at,
            "who": log.actor_email or "", "text": log.detail, "url": "",
        })
    if not stage_logs and opp.stage_changed_at:
        # Pre-batch4 deals only kept the latest stage stamp; say so
        # instead of pretending a full stage history exists.
        events.append({
            "kind": "stage", "label": "阶段变更", "at": opp.stage_changed_at,
            "who": "",
            "text": f"当前阶段「{opp.stage.value}」（仅记录最近一次变更，"
                    "更早的阶段历史未留存）",
            "url": "",
        })
    for quote in opp.quotes or []:
        events.append({
            "kind": "quote", "label": "报价", "at": quote.created_at,
            "who": "",
            "text": f"{quote.quote_number} · {quote.status_label}"
                    + (f" · {quote.currency} {float(quote.total):,.2f}"
                       if quote.total is not None else ""),
            "url": f"/quotes/{quote.id}",
        })
        if quote.sent_at:
            events.append({
                "kind": "quote", "label": "报价发送", "at": quote.sent_at,
                "who": "", "text": quote.quote_number,
                "url": f"/quotes/{quote.id}",
            })
        if quote.first_viewed_at:
            events.append({
                "kind": "quote", "label": "报价查看",
                "at": quote.first_viewed_at, "who": "客户",
                "text": f"{quote.quote_number} 首次打开分享链接"
                        f"（共查看 {quote.view_count or 0} 次）",
                "url": f"/quotes/{quote.id}",
            })
    for sample in opp.samples or []:
        events.append({
            "kind": "sample", "label": "样品", "at": sample.created_at,
            "who": "",
            "text": f"{sample.product_name} × {sample.quantity}",
            "url": f"/samples/{sample.id}",
        })
        if sample.shipped_date:
            events.append({
                "kind": "sample", "label": "样品寄出",
                "at": datetime(sample.shipped_date.year,
                               sample.shipped_date.month,
                               sample.shipped_date.day),
                "who": "",
                "text": f"{sample.product_name}"
                        + (f" · {sample.tracking_number}"
                           if sample.tracking_number else ""),
                "url": f"/samples/{sample.id}",
            })
    for task in (
        db.query(Task)
        .filter(Task.related_type == "opportunity",
                Task.related_id == opp.id)
        .order_by(Task.id.desc()).limit(_SOURCE_CAP).all()
    ):
        events.append({
            "kind": "task", "label": "任务", "at": task.created_at,
            "who": "",
            "text": task.title
                    + (f"（截止 {task.due_date}）" if task.due_date else "")
                    + (" · 已完成" if task.status.value == "done" else ""),
            "url": f"/tasks/{task.id}/edit",
        })
    for note in (
        db.query(Note)
        .filter(Note.opportunity_id == opp.id)
        .order_by(Note.created_at.desc(), Note.id.desc())
        .limit(_SOURCE_CAP).all()
    ):
        events.append({
            "kind": "note", "label": "备注",
            "at": note.recorded_at or note.created_at, "who": "",
            "text": _snippet(note.content, 200), "url": "",
        })
    if opp.notes and opp.notes.strip():
        events.append({
            "kind": "note", "label": "跟进备注",
            "at": opp.updated_at or opp.created_at, "who": "",
            "text": _snippet(opp.notes, 200), "url": "",
        })
    person = opp.person
    channel_events, truncated = _channel_events(
        db, opp.company_id, opp.person_id,
        person.email if person else "", person.phone if person else "")
    events.extend(channel_events)
    return _paginate(events, page, truncated)


def person_timeline(db: Session, person, page: int = 1) -> dict:
    """Cross-channel conversation timeline for one contact."""
    events, truncated = _channel_events(
        db, person.company_id, person.id, person.email, person.phone)
    for note in (
        db.query(Note)
        .filter(Note.person_id == person.id)
        .order_by(Note.created_at.desc(), Note.id.desc())
        .limit(_SOURCE_CAP).all()
    ):
        events.append({
            "kind": "note", "label": "备注", "at": note.created_at,
            "who": "", "text": _snippet(getattr(note, "body", "") or
                                        getattr(note, "content", ""), 200),
            "url": "",
        })
    return _paginate(events, page, truncated)
