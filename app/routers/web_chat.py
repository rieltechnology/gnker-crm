"""Website live chat — public widget API + workbench inbox.

Public API (no login; called cross-origin from gnker.com, CORS is
restricted to the public site origins in app/main.py):

- POST /api/web-chat/conversations          create or resume by token
- POST /api/web-chat/conversations/{token}/messages   visitor sends;
  the AI reply (or fallback) comes back in the same response
- GET  /api/web-chat/conversations/{token}/messages?after_id=N
  polling for agent/AI replies
- POST /api/web-chat/conversations/{token}/email      leave an email

Abuse controls: per-IP and per-conversation rate limits, message
length cap, a honeypot field (``website`` — real visitors never fill
it; filled means silently dropped), and Origin allowlisting when an
Origin header is present. Only a hashed IP is stored.

Workbench pages (login required, like every other page):

- GET  /web-chat                 conversation list, unread first
- GET  /web-chat/{id}            thread; marks visitor messages read
- POST /web-chat/{id}/reply      agent reply (stops AI auto-reply)
- POST /web-chat/{id}/close      close the conversation
"""

import re
import secrets

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.web_chat import (
    SENDER_AGENT,
    SENDER_VISITOR,
    STATUS_OPEN,
    WebChatConversation,
    WebChatMessage,
)
from app.rendering import templates
from app.routers.common import page_ctx
from app.services import web_chat as chat

router = APIRouter(tags=["web-chat"])

ALLOWED_ORIGINS = {"https://gnker.com", "https://www.gnker.com"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Rate limits (window seconds, max events). Polling is generous —
# the widget polls every few seconds while open.
LIMIT_CREATE = (600, 10)       # per IP: 10 new conversations / 10 min
LIMIT_SEND_IP = (60, 30)       # per IP: 30 messages / min
LIMIT_SEND_CONV = (60, 20)     # per conversation: 20 messages / min
LIMIT_POLL_IP = (60, 240)      # per IP: 240 polls / min


def _client_ip(request: Request) -> str:
    # Behind Cloudflare + nginx the real visitor IP arrives in
    # CF-Connecting-IP / X-Forwarded-For; fall back to the socket.
    cf = request.headers.get("cf-connecting-ip", "").strip()
    if cf:
        return cf
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else ""


def _origin_ok(request: Request) -> bool:
    origin = request.headers.get("origin", "").strip()
    # No Origin (curl, same-origin) is allowed through to the other
    # checks; a present-but-foreign Origin is rejected outright.
    return not origin or origin in ALLOWED_ORIGINS


def _msg_json(msg: WebChatMessage) -> dict:
    return {
        "id": msg.id,
        "sender": msg.sender,
        "body": msg.body,
        "created_at": msg.created_at.isoformat() + "Z"
        if msg.created_at
        else "",
    }


def _conversation_json(conv: WebChatConversation) -> dict:
    return {
        "token": conv.visitor_token,
        "status": conv.status,
        "needs_human": bool(conv.needs_human),
        "has_email": bool(conv.visitor_email),
    }


def _get_conversation(db: Session, token: str) -> WebChatConversation | None:
    if not token or len(token) > 80:
        return None
    return (
        db.query(WebChatConversation)
        .filter(WebChatConversation.visitor_token == token)
        .first()
    )


async def _json_body(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


# ------------------------------------------------------------------
# Public widget API
# ------------------------------------------------------------------


@router.post("/api/web-chat/conversations")
async def create_conversation(request: Request, db: Session = Depends(get_db)):
    if not _origin_ok(request):
        return JSONResponse({"detail": "origin not allowed"}, status_code=403)
    data = await _json_body(request)
    if data.get("website"):  # honeypot
        return JSONResponse({"detail": "ok"}, status_code=200)
    ip_hash = chat.hash_ip(_client_ip(request))

    token = str(data.get("token") or "").strip()
    if token:
        conv = _get_conversation(db, token)
        if conv is not None:
            messages = (
                db.query(WebChatMessage)
                .filter(WebChatMessage.conversation_id == conv.id)
                .order_by(WebChatMessage.id)
                .all()
            )
            return {
                "conversation": _conversation_json(conv),
                "messages": [_msg_json(m) for m in messages],
                "resumed": True,
            }
        # Unknown token: fall through and create a fresh conversation.

    window, limit = LIMIT_CREATE
    if chat.rate_limited(f"create:{ip_hash}", limit, window):
        return JSONResponse({"detail": "too many requests"}, status_code=429)

    conv = WebChatConversation(
        visitor_token=secrets.token_urlsafe(32),
        source_page=str(data.get("page") or "")[:500],
        language=str(data.get("language") or "")[:20],
        ip_hash=ip_hash,
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return {
        "conversation": _conversation_json(conv),
        "messages": [],
        "resumed": False,
    }


@router.post("/api/web-chat/conversations/{token}/messages")
async def send_message(
    token: str, request: Request, db: Session = Depends(get_db)
):
    if not _origin_ok(request):
        return JSONResponse({"detail": "origin not allowed"}, status_code=403)
    conv = _get_conversation(db, token)
    if conv is None:
        return JSONResponse({"detail": "conversation not found"}, status_code=404)
    data = await _json_body(request)
    if data.get("website"):  # honeypot: silently drop
        return {"ok": True, "messages": []}
    body = str(data.get("body") or "").strip()
    if not body:
        return JSONResponse({"detail": "empty message"}, status_code=422)
    if len(body) > chat.MAX_MESSAGE_CHARS:
        return JSONResponse({"detail": "message too long"}, status_code=422)
    if conv.status != STATUS_OPEN:
        return JSONResponse({"detail": "conversation closed"}, status_code=409)

    ip_hash = chat.hash_ip(_client_ip(request))
    window, limit = LIMIT_SEND_IP
    if chat.rate_limited(f"send-ip:{ip_hash}", limit, window):
        return JSONResponse({"detail": "too many requests"}, status_code=429)
    window, limit = LIMIT_SEND_CONV
    if chat.rate_limited(f"send-conv:{conv.id}", limit, window):
        return JSONResponse({"detail": "too many requests"}, status_code=429)

    first_visitor_message = (
        db.query(WebChatMessage)
        .filter(
            WebChatMessage.conversation_id == conv.id,
            WebChatMessage.sender == SENDER_VISITOR,
        )
        .count()
        == 0
    )
    visitor_msg = chat.add_message(db, conv, SENDER_VISITOR, body)
    db.commit()
    db.refresh(visitor_msg)
    replies = [visitor_msg]

    if first_visitor_message:
        chat.send_alert(db, conv, "网站有新的聊天咨询")
        db.commit()

    if not conv.needs_human:
        replies.append(chat.ai_reply(db, conv))
        db.commit()

    return {
        "ok": True,
        "conversation": _conversation_json(conv),
        "messages": [_msg_json(m) for m in replies],
    }


@router.get("/api/web-chat/conversations/{token}/messages")
def poll_messages(
    token: str,
    request: Request,
    after_id: int = 0,
    db: Session = Depends(get_db),
):
    if not _origin_ok(request):
        return JSONResponse({"detail": "origin not allowed"}, status_code=403)
    conv = _get_conversation(db, token)
    if conv is None:
        return JSONResponse({"detail": "conversation not found"}, status_code=404)
    ip_hash = chat.hash_ip(_client_ip(request))
    window, limit = LIMIT_POLL_IP
    if chat.rate_limited(f"poll:{ip_hash}", limit, window):
        return JSONResponse({"detail": "too many requests"}, status_code=429)
    messages = (
        db.query(WebChatMessage)
        .filter(
            WebChatMessage.conversation_id == conv.id,
            WebChatMessage.id > after_id,
        )
        .order_by(WebChatMessage.id)
        .limit(100)
        .all()
    )
    return {
        "conversation": _conversation_json(conv),
        "messages": [_msg_json(m) for m in messages],
    }


@router.post("/api/web-chat/conversations/{token}/email")
async def submit_email(
    token: str, request: Request, db: Session = Depends(get_db)
):
    if not _origin_ok(request):
        return JSONResponse({"detail": "origin not allowed"}, status_code=403)
    conv = _get_conversation(db, token)
    if conv is None:
        return JSONResponse({"detail": "conversation not found"}, status_code=404)
    data = await _json_body(request)
    if data.get("website"):  # honeypot
        return {"ok": True}
    email = str(data.get("email") or "").strip()[:255]
    if not EMAIL_RE.match(email):
        return JSONResponse({"detail": "invalid email"}, status_code=422)
    conv.visitor_email = email
    db.commit()
    chat.send_alert(db, conv, "网站聊天访客留了邮箱")
    db.commit()
    return {"ok": True, "conversation": _conversation_json(conv)}


# ------------------------------------------------------------------
# Workbench inbox
# ------------------------------------------------------------------


@router.get("/web-chat")
def inbox(request: Request, db: Session = Depends(get_db)):
    unread = (
        db.query(
            WebChatMessage.conversation_id,
            func.count(WebChatMessage.id).label("n"),
        )
        .filter(
            WebChatMessage.sender == SENDER_VISITOR,
            WebChatMessage.is_read == False,  # noqa: E712
        )
        .group_by(WebChatMessage.conversation_id)
        .subquery()
    )
    rows = (
        db.query(WebChatConversation, unread.c.n)
        .outerjoin(unread, unread.c.conversation_id == WebChatConversation.id)
        .order_by(
            func.coalesce(unread.c.n, 0).desc(),
            WebChatConversation.last_message_at.desc(),
        )
        .limit(100)
        .all()
    )
    conversations = []
    for conv, unread_n in rows:
        last = (
            db.query(WebChatMessage)
            .filter(WebChatMessage.conversation_id == conv.id)
            .order_by(WebChatMessage.id.desc())
            .first()
        )
        conversations.append(
            {"conv": conv, "unread": unread_n or 0, "last": last}
        )
    return templates.TemplateResponse(
        request,
        "web_chat/list.html",
        page_ctx(request, "web_chat", conversations=conversations),
    )


@router.get("/web-chat/{conversation_id}")
def thread(
    conversation_id: int, request: Request, db: Session = Depends(get_db)
):
    conv = db.get(WebChatConversation, conversation_id)
    if conv is None:
        return RedirectResponse(url="/web-chat", status_code=303)
    messages = (
        db.query(WebChatMessage)
        .filter(WebChatMessage.conversation_id == conv.id)
        .order_by(WebChatMessage.id)
        .all()
    )
    changed = False
    for msg in messages:
        if msg.sender == SENDER_VISITOR and not msg.is_read:
            msg.is_read = True
            changed = True
    if changed:
        db.commit()
    return templates.TemplateResponse(
        request,
        "web_chat/detail.html",
        page_ctx(request, "web_chat", conv=conv, messages=messages),
    )


@router.post("/web-chat/{conversation_id}/reply")
def agent_reply(
    conversation_id: int,
    body: str = Form(""),
    db: Session = Depends(get_db),
):
    conv = db.get(WebChatConversation, conversation_id)
    if conv is None:
        return RedirectResponse(url="/web-chat", status_code=303)
    body = body.strip()[: chat.MAX_MESSAGE_CHARS]
    if body and conv.status == STATUS_OPEN:
        chat.add_message(db, conv, SENDER_AGENT, body)
        # A human is on it now — AI stops auto-replying here.
        conv.needs_human = True
        db.commit()
    return RedirectResponse(
        url=f"/web-chat/{conversation_id}", status_code=303
    )


@router.post("/web-chat/{conversation_id}/close")
def agent_close(conversation_id: int, db: Session = Depends(get_db)):
    conv = db.get(WebChatConversation, conversation_id)
    if conv is not None and conv.status == STATUS_OPEN:
        chat.close_conversation(db, conv)
        db.commit()
    return RedirectResponse(
        url=f"/web-chat/{conversation_id}", status_code=303
    )
