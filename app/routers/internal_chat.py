"""Internal staff chat — DM + groups, @mentions, attachments, quote
reply, forwarded CRM record cards. All data on our own server;
disabled users cannot log in, so access ends immediately. Membership
is checked server-side on every read/write.
"""

import json
import os
import re
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import Company, Opportunity, User
from app.models.functional import (
    InternalConversation, InternalMember, InternalMessage,
)
from app.rendering import templates
from app.routers.common import page_ctx
from app.services.auth import get_current_user
from app.services.functional import notify
from app.services.permissions import owner_visible

router = APIRouter(tags=["internal_chat"])

MAX_ATTACHMENT = 10 * 1024 * 1024
MAX_BODY_CHARS = 4000


def _member(db, conv_id, user_id):
    return (db.query(InternalMember)
            .filter(InternalMember.conversation_id == conv_id,
                    InternalMember.user_id == user_id).first())


def _conv_title(db, conv, me_id):
    if conv.kind == "group":
        return conv.title or "群聊"
    others = [m.user_id for m in conv.members if m.user_id != me_id]
    if others:
        other = db.get(User, others[0])
        if other:
            return other.display_name or other.email
    return "私聊"


def _unread_counts(db, user_id):
    counts = {}
    for member in db.query(InternalMember).filter(
            InternalMember.user_id == user_id).all():
        counts[member.conversation_id] = (
            db.query(func.count(InternalMessage.id))
            .filter(InternalMessage.conversation_id == member.conversation_id,
                    InternalMessage.id > member.last_read_message_id,
                    InternalMessage.sender_id != user_id).scalar() or 0)
    return counts


@router.get("/api/internal-chat/unread")
def unread_api(db: Session = Depends(get_db),
               user: User = Depends(get_current_user)):
    counts = _unread_counts(db, user.id)
    return {"unread": sum(counts.values()), "by_conversation": counts}


@router.get("/internal-chat")
def chat_page(request: Request, conv: int = 0, error: str = "",
              db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    memberships = (db.query(InternalMember)
                   .filter(InternalMember.user_id == user.id).all())
    conv_ids = [m.conversation_id for m in memberships]
    conversations = []
    if conv_ids:
        rows = (db.query(InternalConversation)
                .filter(InternalConversation.id.in_(conv_ids))
                .order_by(InternalConversation.updated_at.desc()).all())
        counts = _unread_counts(db, user.id)
        for row in rows:
            last = (db.query(InternalMessage)
                    .filter(InternalMessage.conversation_id == row.id)
                    .order_by(InternalMessage.id.desc()).first())
            conversations.append({
                "conv": row, "title": _conv_title(db, row, user.id),
                "unread": counts.get(row.id, 0),
                "last": (last.body or last.attachment_name or "卡片")[:60] if last else "",
                "members": len(row.members)})
    selected = None
    messages = []
    members = []
    if conv and _member(db, conv, user.id):
        selected = db.get(InternalConversation, conv)
        raw = (db.query(InternalMessage)
               .filter(InternalMessage.conversation_id == conv)
               .order_by(InternalMessage.id.desc()).limit(100).all())
        raw.reverse()
        users = {u.id: u for u in db.query(User).all()}
        by_id = {m.id: m for m in raw}
        for msg in raw:
            sender = users.get(msg.sender_id)
            messages.append({
                "msg": msg,
                "sender_name": (sender.display_name or sender.email) if sender else "?",
                "mine": msg.sender_id == user.id,
                "card": json.loads(msg.card_json) if msg.card_json else None,
                "reply_to": by_id.get(msg.reply_to_id),
                "mentions_me": user.id in json.loads(msg.mentions_json or "[]"),
            })
        members = [users.get(m.user_id) for m in selected.members]
        member = _member(db, conv, user.id)
        if raw:
            member.last_read_message_id = max(member.last_read_message_id, raw[-1].id)
            db.commit()
    staff = (db.query(User).filter(User.is_active == True)  # noqa: E712
             .order_by(User.id).all())
    return templates.TemplateResponse(
        request, "functional/internal_chat.html",
        page_ctx(request, "internal_chat", error=error,
                 conversations=conversations,
                 selected=selected,
                 selected_title=_conv_title(db, selected, user.id) if selected else "",
                 messages=messages, members=[m for m in members if m],
                 staff=[s for s in staff if s.id != user.id]))


@router.post("/internal-chat/dm")
def dm_create(peer_id: int = Form(...), db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    peer = db.get(User, peer_id)
    if peer is None or not peer.is_active or peer.id == user.id:
        return RedirectResponse(
            url="/internal-chat?error=请选择一位有效的同事", status_code=303)
    mine = {m.conversation_id for m in db.query(InternalMember)
            .filter(InternalMember.user_id == user.id).all()}
    for member in db.query(InternalMember).filter(
            InternalMember.user_id == peer.id).all():
        if member.conversation_id in mine:
            conv = db.get(InternalConversation, member.conversation_id)
            if conv and conv.kind == "dm":
                return RedirectResponse(
                    url=f"/internal-chat?conv={conv.id}", status_code=303)
    conv = InternalConversation(kind="dm", created_by=user.id)
    db.add(conv)
    db.flush()
    db.add_all([InternalMember(conversation_id=conv.id, user_id=user.id),
                InternalMember(conversation_id=conv.id, user_id=peer.id)])
    db.commit()
    return RedirectResponse(url=f"/internal-chat?conv={conv.id}", status_code=303)


@router.post("/internal-chat/group")
async def group_create(request: Request, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    form = await request.form()
    title = str(form.get("title") or "").strip()[:255] or "群聊"
    member_ids = {user.id}
    for raw in form.getlist("member_ids"):
        try:
            member_ids.add(int(raw))
        except (TypeError, ValueError):
            pass
    valid = [u.id for u in db.query(User).filter(
        User.id.in_(member_ids), User.is_active == True).all()]  # noqa: E712
    if len(valid) < 2:
        return RedirectResponse(
            url="/internal-chat?error=群聊至少需要2人，请至少勾选一位同事",
            status_code=303)
    conv = InternalConversation(kind="group", title=title, created_by=user.id)
    db.add(conv)
    db.flush()
    db.add_all([InternalMember(conversation_id=conv.id, user_id=uid)
                for uid in valid])
    db.commit()
    return RedirectResponse(url=f"/internal-chat?conv={conv.id}", status_code=303)


def _card_for(db, user, kind, record_id):
    """Forwarded record card; visibility checked like detail pages."""
    if kind == "company":
        obj = db.get(Company, record_id)
        if obj and not obj.deleted_at and owner_visible(obj, user):
            return {"kind": kind, "id": obj.id, "title": obj.name,
                    "subtitle": " · ".join(x for x in [obj.country, obj.type] if x),
                    "url": f"/companies/{obj.id}"}
    if kind == "opportunity":
        obj = db.get(Opportunity, record_id)
        if obj and not obj.deleted_at and owner_visible(obj, user):
            return {"kind": kind, "id": obj.id, "title": obj.title,
                    "subtitle": obj.stage.value, "url": f"/opportunities/{obj.id}"}
    if kind in ("whatsapp", "messenger", "web_chat", "mail"):
        url = {"whatsapp": "/whatsapp", "messenger": "/messenger",
               "web_chat": "/web-chat", "mail": f"/mail/{record_id}"}[kind]
        return {"kind": kind, "id": record_id, "title": f"{kind} 会话",
                "subtitle": "点开直达", "url": url}
    return None


@router.post("/internal-chat/{conv_id}/send")
async def send_message(conv_id: int, request: Request,
                       body: str = Form(""), reply_to_id: str = Form(""),
                       card_kind: str = Form(""), card_id: str = Form(""),
                       file: UploadFile | None = File(None),
                       db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    if not _member(db, conv_id, user.id):
        return JSONResponse({"detail": "不是该会话成员"}, status_code=403)
    if len(body or "") > MAX_BODY_CHARS:
        return RedirectResponse(
            url=f"/internal-chat?conv={conv_id}&error=消息太长，最多{MAX_BODY_CHARS}字",
            status_code=303)
    reply_to = None
    if reply_to_id and reply_to_id.isdigit():
        reply_to = (db.query(InternalMessage)
                    .filter(InternalMessage.id == int(reply_to_id),
                            InternalMessage.conversation_id == conv_id)
                    .first())
        if reply_to is None:
            return RedirectResponse(
                url=f"/internal-chat?conv={conv_id}&error=引用消息不在本会话",
                status_code=303)
    conv = db.get(InternalConversation, conv_id)
    card = None
    if card_kind and card_id.isdigit():
        card = _card_for(db, user, card_kind, int(card_id))
    attachment = {}
    if file is not None and file.filename:
        data = await file.read()
        if len(data) > MAX_ATTACHMENT:
            return RedirectResponse(
                url=f"/internal-chat?conv={conv_id}&error=附件超过10MB",
                status_code=303)
        ext = Path(file.filename).suffix[:10]
        rel = f"internal-chat/{conv_id}/{secrets.token_hex(8)}{ext}"
        dest = Path(settings.uploads_dir) / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        attachment = {"attachment_name": file.filename[:255],
                      "attachment_path": rel,
                      "attachment_mime": file.content_type or "",
                      "attachment_size": len(data)}
    if not body.strip() and not card and not attachment:
        return RedirectResponse(url=f"/internal-chat?conv={conv_id}",
                                status_code=303)
    # @mentions: match @display_name / @email-prefix of members
    member_ids = [m.user_id for m in conv.members]
    mentions = []
    for uid in member_ids:
        if uid == user.id:
            continue
        member_user = db.get(User, uid)
        if not member_user:
            continue
        names = [member_user.display_name, member_user.email.split("@")[0]]
        if any(n and f"@{n}" in body for n in names):
            mentions.append(uid)
    msg = InternalMessage(
        conversation_id=conv_id, sender_id=user.id, body=body.strip(),
        reply_to_id=reply_to.id if reply_to else None,
        card_json=json.dumps(card, ensure_ascii=False) if card else "",
        mentions_json=json.dumps(mentions), **attachment)
    db.add(msg)
    conv.updated_at = datetime.utcnow()
    db.flush()
    member = _member(db, conv_id, user.id)
    member.last_read_message_id = msg.id
    db.commit()
    title = _conv_title(db, conv, user.id)
    for uid in member_ids:
        if uid == user.id:
            continue
        mentioned = uid in mentions
        notify(db, uid, "mention" if mentioned else "internal_chat",
               f"{'有人@你' if mentioned else '内部消息'} · {title}",
               (body.strip() or (card or {}).get("title", "附件"))[:120],
               f"/internal-chat?conv={conv_id}",
               dedupe_key=f"internal:{msg.id}:{uid}")
    return RedirectResponse(url=f"/internal-chat?conv={conv_id}", status_code=303)


@router.post("/internal-chat/forward")
def forward_card(conv_id: int = Form(...), card_kind: str = Form(...),
                 card_id: int = Form(...), note: str = Form(""),
                 db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """Forward a CRM record card to a colleague conversation."""
    if not _member(db, conv_id, user.id):
        return JSONResponse({"detail": "不是该会话成员"}, status_code=403)
    if len(note or "") > MAX_BODY_CHARS:
        return RedirectResponse(
            url=f"/internal-chat?conv={conv_id}&error=消息太长，最多{MAX_BODY_CHARS}字",
            status_code=303)
    card = _card_for(db, user, card_kind, card_id)
    if card is None:
        return JSONResponse({"detail": "记录不可见"}, status_code=404)
    msg = InternalMessage(conversation_id=conv_id, sender_id=user.id,
                          body=note.strip(),
                          card_json=json.dumps(card, ensure_ascii=False))
    db.add(msg)
    conv = db.get(InternalConversation, conv_id)
    conv.updated_at = datetime.utcnow()
    db.commit()
    for member in conv.members:
        if member.user_id != user.id:
            notify(db, member.user_id, "internal_chat", "同事转发了客户卡片",
                   card["title"], f"/internal-chat?conv={conv_id}",
                   dedupe_key=f"internal:{msg.id}:{member.user_id}")
    return RedirectResponse(url=f"/internal-chat?conv={conv_id}", status_code=303)


@router.get("/internal-chat/attachment/{message_id}")
def attachment_download(message_id: int, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    msg = db.get(InternalMessage, message_id)
    if msg is None or not msg.attachment_path:
        return JSONResponse({"detail": "not found"}, status_code=404)
    if not _member(db, msg.conversation_id, user.id):
        return JSONResponse({"detail": "不是该会话成员"}, status_code=403)
    path = Path(settings.uploads_dir) / msg.attachment_path
    if not path.is_file():
        return JSONResponse({"detail": "文件不存在"}, status_code=404)
    return FileResponse(path, filename=msg.attachment_name,
                        media_type=msg.attachment_mime or None)


@router.get("/api/internal-chat/conversations")
def conversations_api(db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    ids = [m.conversation_id for m in db.query(InternalMember)
           .filter(InternalMember.user_id == user.id).all()]
    items = []
    if ids:
        for conv in (db.query(InternalConversation)
                     .filter(InternalConversation.id.in_(ids))
                     .order_by(InternalConversation.updated_at.desc()).all()):
            items.append({"id": conv.id, "title": _conv_title(db, conv, user.id),
                          "kind": conv.kind})
    return {"items": items}
