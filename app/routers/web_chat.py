"""Website live chat — public widget API + workbench inbox.

Public API (no login; called cross-origin from gnker.com, CORS is
restricted to the public site origins in app/main.py):

- POST /api/web-chat/conversations          create or resume by token
- POST /api/web-chat/conversations/{token}/messages   visitor sends;
  the AI reply (or fallback) comes back in the same response
- GET  /api/web-chat/conversations/{token}/messages?after_id=N
  polling for agent/AI replies
- POST /api/web-chat/conversations/{token}/email      leave an email
- GET  /api/web-chat/presets                visitor-facing presets
  (enabled FAQ questions, welcome, proactive popup; never shortcuts)
- POST /api/web-chat/conversations/{token}/faq   tap an FAQ chip;
  the preset answer comes back instantly, no AI call
- POST /api/web-chat/conversations/{token}/human  "Talk to a human":
  flags needs_human (AI stops), posts the preset human message,
  alerts sales@ once; repeat taps do not re-alert

Abuse controls: per-IP and per-conversation rate limits, message
length cap, a honeypot field (``website`` — real visitors never fill
it; filled means silently dropped), and Origin allowlisting when an
Origin header is present. Only a hashed IP is stored.

Workbench pages (login required, like every other page):

- GET  /web-chat                 conversation list, unread first
- GET  /web-chat/{id}            thread; marks visitor messages read
- POST /web-chat/{id}/reply      agent reply (stops AI auto-reply)
- POST /web-chat/{id}/close      close the conversation
- GET  /web-chat/presets         auto-reply preset config page
- POST /web-chat/presets         save presets (FAQ / shortcuts /
  proactive popup / welcome), effective on next widget load
"""

import re
import secrets

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Person, User
from app.models.web_chat import (
    MGMT_LABELS,
    MGMT_STATUSES,
    SENDER_AGENT,
    SENDER_AI,
    SENDER_VISITOR,
    STATUS_CLOSED,
    STATUS_OPEN,
    WebChatConversation,
    WebChatMessage,
)
from app.services.profile_rail import build_profile_rail
from app.rendering import templates
from app.routers.common import (
    page_ctx,
    paginate_list,
    queue_neighbors,
    queue_qs,
    with_queue,
)

QUEUE_KEYS = ("status", "mine", "q", "unread", "overdue", "high",
              "page", "per_page")
from app.services import attention, web_chat as chat
from app.services import web_chat_presets as presets
from app.services.auth import get_admin_user, get_current_user
from app.services.language import contains_cjk, language_name

router = APIRouter(tags=["web-chat"])

from app.services.auth import get_current_user as chat_current_user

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

    from app.services.geo_country import visitor_country

    country_code, country_name = visitor_country(
        request.headers, _client_ip(request)
    )
    token = str(data.get("token") or "").strip()
    if token:
        conv = _get_conversation(db, token)
        if conv is not None:
            from app.services.attribution import parse_utm, stamp

            if stamp(conv, parse_utm(str(data.get("page") or ""))):
                db.add(conv)
                db.commit()
            if country_code and not conv.visitor_country_code:
                conv.visitor_country_code = country_code
                conv.visitor_country = country_name
                db.add(conv)
                db.commit()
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
        visitor_country_code=country_code,
        visitor_country=country_name,
        ip_hash=ip_hash,
    )
    from app.services.attribution import parse_utm, stamp

    stamp(conv, parse_utm(conv.source_page))
    db.add(conv)
    db.flush()
    from app.services.permissions import auto_assign
    auto_assign(db, conv, country=country_name)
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
    chat.grade_lead(db, conv)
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
    conv.visitor_email = email.lower()
    chat.link_identity_by_email(db, conv, email)
    chat.grade_lead(db, conv)
    db.commit()
    chat.send_alert(db, conv, "网站聊天访客留了邮箱")
    db.commit()
    return {"ok": True, "conversation": _conversation_json(conv)}


@router.post("/api/web-chat/conversations/{token}/human")
async def talk_to_human(
    token: str, request: Request, db: Session = Depends(get_db)
):
    """Visitor asks for a human: AI stops, team is alerted once."""
    if not _origin_ok(request):
        return JSONResponse({"detail": "origin not allowed"}, status_code=403)
    conv = _get_conversation(db, token)
    if conv is None:
        return JSONResponse(
            {"detail": "conversation not found"}, status_code=404
        )
    data = await _json_body(request)
    if data.get("website"):  # honeypot: silently drop
        return {"ok": True, "messages": []}
    if conv.status != STATUS_OPEN:
        return JSONResponse({"detail": "conversation closed"}, status_code=409)
    ip_hash = chat.hash_ip(_client_ip(request))
    window, limit = LIMIT_SEND_IP
    if chat.rate_limited(f"send-ip:{ip_hash}", limit, window):
        return JSONResponse({"detail": "too many requests"}, status_code=429)

    if conv.needs_human:
        # Already with a human: no duplicate message, no re-alert.
        return {
            "ok": True,
            "already_human": True,
            "conversation": _conversation_json(conv),
            "messages": [],
        }
    conv.needs_human = True
    message = presets.get_presets(db)["human"]["message"]
    msg = chat.add_message(db, conv, SENDER_AGENT, message)
    db.commit()
    db.refresh(msg)
    chat.send_alert(db, conv, "网站聊天访客要求真人客服，请跟进")
    db.commit()
    return {
        "ok": True,
        "already_human": False,
        "conversation": _conversation_json(conv),
        "messages": [_msg_json(msg)],
    }


@router.get("/api/web-chat/presets")
def public_presets(request: Request, db: Session = Depends(get_db)):
    if not _origin_ok(request):
        return JSONResponse({"detail": "origin not allowed"}, status_code=403)
    ip_hash = chat.hash_ip(_client_ip(request))
    window, limit = LIMIT_POLL_IP
    if chat.rate_limited(f"presets:{ip_hash}", limit, window):
        return JSONResponse({"detail": "too many requests"}, status_code=429)
    return presets.public_presets(db)


@router.post("/api/web-chat/conversations/{token}/faq")
async def faq_answer(
    token: str, request: Request, db: Session = Depends(get_db)
):
    """FAQ chip tap: preset answer instantly, AI is never called."""
    if not _origin_ok(request):
        return JSONResponse({"detail": "origin not allowed"}, status_code=403)
    conv = _get_conversation(db, token)
    if conv is None:
        return JSONResponse(
            {"detail": "conversation not found"}, status_code=404
        )
    data = await _json_body(request)
    if data.get("website"):  # honeypot: silently drop
        return {"ok": True, "messages": []}
    faq = presets.find_faq(db, str(data.get("faq_id") or ""))
    if faq is None:
        return JSONResponse({"detail": "faq not found"}, status_code=404)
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
    visitor_msg = chat.add_message(db, conv, SENDER_VISITOR, faq["question"])
    answer_msg = chat.add_message(db, conv, SENDER_AI, faq["answer"])
    db.commit()
    db.refresh(visitor_msg)
    db.refresh(answer_msg)
    if first_visitor_message:
        chat.send_alert(db, conv, "网站有新的聊天咨询")
        db.commit()
    return {
        "ok": True,
        "conversation": _conversation_json(conv),
        "messages": [_msg_json(visitor_msg), _msg_json(answer_msg)],
    }


# ------------------------------------------------------------------
# Workbench inbox
# ------------------------------------------------------------------


@router.get("/web-chat/install")
def install_page(request: Request, db: Session = Depends(get_db)):
    """手机安装说明（安卓 APK + iPhone PWA），登录后可见。

    APK download URL lives in app_settings key
    "crm_android_apk_url" (empty = 准备中 placeholder). When the APK
    is built, upload it somewhere downloadable and save the URL in
    that setting — no code change needed.
    """
    from app.services.app_settings import get_setting

    return templates.TemplateResponse(
        request,
        "web_chat/install.html",
        page_ctx(
            request,
            "web_chat",
            apk_url=(get_setting(db, "crm_android_apk_url") or "").strip(),
        ),
    )


@router.get("/web-chat/presets")
def presets_page(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return templates.TemplateResponse(
        request,
        "web_chat/presets.html",
        page_ctx(
            request, "web_chat", presets=presets.get_presets(db)
        ),
    )


@router.post("/web-chat/presets")
async def presets_save(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    form = await request.form()

    def rows(prefix, fields):
        out = []
        ids = form.getlist(f"{prefix}_id")
        for i, row_id in enumerate(ids):
            row = {"id": row_id}
            for field in fields:
                values = form.getlist(f"{prefix}_{field}")
                row[field] = values[i] if i < len(values) else ""
            row["enabled"] = form.get(f"{prefix}_enabled_{i}") == "1"
            out.append(row)
        return out

    try:
        delay = int(form.get("proactive_delay") or 30)
    except (TypeError, ValueError):
        delay = 30
    presets.save_presets(
        db,
        {
            "welcome": form.get("welcome") or "",
            "presence": {
                "online": form.get("presence_online") == "1",
                "offline_message": form.get("offline_message") or "",
            },
            "human": {"message": form.get("human_message") or ""},
            "proactive": {
                "enabled": form.get("proactive_enabled") == "1",
                "delay_seconds": delay,
                "message": form.get("proactive_message") or "",
            },
            "faqs": rows("faq", ["question", "answer", "sort"]),
            "shortcuts": rows("shortcut", ["name", "content"]),
            "glossary": rows("glossary", ["term", "note"]),
        },
    )
    return RedirectResponse(url="/web-chat/presets?saved=1", status_code=303)


@router.post("/web-chat/presence")
def presence_toggle(
    request: Request,
    online: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    """Quick 在线/离线 switch from the console list; visitor widget
    reads it via /api/web-chat/presets."""
    doc = presets.get_presets(db)
    doc["presence"]["online"] = online == "1"
    presets.save_presets(db, doc)
    return RedirectResponse(
        url=with_queue("/web-chat", request, QUEUE_KEYS), status_code=303)


WAITING_ALERT_HOURS = 4


def _entry(db, conv, unread_n, user_id):
    from datetime import datetime, timedelta

    last = (
        db.query(WebChatMessage)
        .filter(WebChatMessage.conversation_id == conv.id)
        .order_by(WebChatMessage.id.desc())
        .first()
    )
    person = db.get(Person, conv.person_id) if conv.person_id else None
    company = db.get(Company, conv.company_id) if conv.company_id else None
    assignee = (
        db.get(User, conv.assigned_user_id) if conv.assigned_user_id else None
    )
    waiting_label, waiting_overdue = "", False
    if conv.mgmt_status == "pending" and conv.last_visitor_at:
        waited = datetime.utcnow() - conv.last_visitor_at
        hours = waited.total_seconds() / 3600
        if hours >= 1:
            waiting_label = f"已等 {int(hours)} 小时"
        elif waited.total_seconds() >= 60:
            waiting_label = f"已等 {int(waited.total_seconds() // 60)} 分钟"
        waiting_overdue = hours > WAITING_ALERT_HOURS
    name = (
        (person.name if person else "")
        or conv.visitor_email
        or f"网站访客 #{conv.id}"
    )
    return {
        "conv": conv,
        "unread": unread_n or 0,
        "last": last,
        "person": person,
        "company": company,
        "assignee": assignee,
        "name": name,
        "lang_name": language_name(chat.conversation_language(db, conv)),
        "waiting_label": waiting_label,
        "waiting_overdue": waiting_overdue,
        "attention": attention.classify(
            status=conv.mgmt_status,
            assigned_user_id=conv.assigned_user_id,
            current_user_id=user_id or None,
            unread=unread_n or 0,
            last_inbound_at=conv.last_visitor_at,
            last_inbound_text=(last.body if last and last.sender == SENDER_VISITOR else ""),
            snoozed_until=conv.snoozed_until,
        ),
    }


def _list_context(request, db, user):
    params = request.query_params
    status_filter = params.get("status")
    if status_filter not in MGMT_STATUSES:
        status_filter = None
    mine_filter = params.get("mine") == "1"
    unread_filter = params.get("unread") == "1"
    overdue_filter = params.get("overdue") == "1"
    high_filter = params.get("high") == "1"
    search_q = (params.get("q") or "").strip()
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
        .order_by(WebChatConversation.last_message_at.desc())
        .all()
    )
    entries = [_entry(db, conv, n, user.id if user else 0) for conv, n in rows]
    entries.sort(key=lambda e: e["attention"]["snoozed"])  # snoozed sink, stable
    counts = {"all": len(entries), "mine": 0, "unread_convs": 0,
              "unread_total": 0, "overdue": 0, "high": 0}
    for e in entries:
        counts[e["conv"].mgmt_status] = counts.get(e["conv"].mgmt_status, 0) + 1
        if e["unread"]:
            counts["unread_convs"] += 1
            counts["unread_total"] += e["unread"]
        if e.get("waiting_overdue"):
            counts["overdue"] += 1
        if e["conv"].high_intent and e["conv"].mgmt_status == "pending":
            counts["high"] += 1
        if user and e["conv"].assigned_user_id == user.id:
            counts["mine"] += 1
    filtered = entries
    if status_filter:
        filtered = [e for e in filtered if e["conv"].mgmt_status == status_filter]
    if mine_filter and user:
        filtered = [e for e in filtered if e["conv"].assigned_user_id == user.id]
    if unread_filter:
        filtered = [e for e in filtered if e["unread"]]
    if overdue_filter:
        filtered = [e for e in filtered if e.get("waiting_overdue")]
    if high_filter:
        filtered = [e for e in filtered if e["conv"].high_intent]
    if search_q:
        needle = search_q.lower()
        filtered = [
            e for e in filtered
            if needle in " ".join([
                e["name"], e["conv"].visitor_email or "",
                e["conv"].visitor_country or "",
                e["conv"].visitor_country_code or "",
                e["conv"].source_page or "",
                e["company"].name if e["company"] else "",
                (e["last"].body if e["last"] else "") or "",
            ]).lower()
        ]
    pagination = paginate_list(filtered, request)

    def _chip(label, count, overrides, active, alert=False):
        return {"label": label, "count": count, "active": active,
                "alert": alert,
                "href": with_queue("/web-chat", request, QUEUE_KEYS,
                                   overrides)}

    # Data strip: high-intent / unread / overdue — the counts the
    # status tabs do not carry — clickable to filter the queue.
    queue_strip = [
        _chip("高意向待回复", counts["high"],
              {"high": "1", "status": "pending", "unread": None,
               "overdue": None, "page": None},
              high_filter, alert=True),
        _chip("未读会话", counts["unread_convs"],
              {"unread": "1", "overdue": None, "high": None,
               "page": None},
              unread_filter, alert=True),
        _chip(f"超时{WAITING_ALERT_HOURS}h+", counts["overdue"],
              {"overdue": "1", "unread": None, "high": None,
               "page": None},
              overdue_filter, alert=True),
    ]
    return dict(
        conversations=pagination.items,
        pagination=pagination,
        status_filter=status_filter,
        mine_filter=mine_filter,
        unread_filter=unread_filter,
        overdue_filter=overdue_filter,
        high_filter=high_filter,
        search_q=search_q,
        counts=counts,
        queue_qs=queue_qs(request, QUEUE_KEYS),
        queue_strip=queue_strip,
        queue_order=[f"/web-chat/{e['conv'].id}" for e in filtered],
        mgmt_labels=MGMT_LABELS,
        waiting_alert_hours=WAITING_ALERT_HOURS,
        presence=presets.get_presets(db)["presence"],
    )


def _console_context(request, db, user, selected=None, error="", ok="",
                     draft="", summary_draft=""):
    ctx = _list_context(request, db, user)
    ctx.update(selected=selected, error=error, ok=ok, draft=draft,
               summary_draft=summary_draft)
    _order = ctx.pop("queue_order", [])
    if selected is not None:
        _prev, _next = queue_neighbors(
            _order, f"/web-chat/{selected.id}", request, QUEUE_KEYS,
            ctx["pagination"].per_page if ctx.get("pagination") else 20)
        ctx.update(queue_prev=_prev, queue_next=_next,
                   queue_prev_label="上一会话",
                   queue_next_label="下一会话")
    if selected is not None:
        conv = selected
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
        failed = chat.ensure_message_translations(db, messages)
        lang = chat.conversation_language(db, conv)
        person = db.get(Person, conv.person_id) if conv.person_id else None
        company = db.get(Company, conv.company_id) if conv.company_id else None
        if company is None and person is not None:
            company = db.get(Company, person.company_id)
        ctx.update(
            conv=conv,
            messages=messages,
            shortcuts=presets.enabled_shortcuts(db),
            lang_name=language_name(lang),
            lang_code=lang,
            translate_failed=failed,
            person=person,
            company=company,
            customer_name=(person.name if person else "")
            or conv.visitor_email or f"网站访客 #{conv.id}",
            profile_rail=build_profile_rail(
                db,
                company.id if company else None,
                person.id if person else None,
                country_hint=conv.visitor_country,
                country_code_hint=conv.visitor_country_code,
            ),
            rail_next=with_queue(f"/web-chat/{conv.id}", request, QUEUE_KEYS),
            rail_source="网站询盘",
            people=db.query(Person).order_by(Person.name.asc()).limit(200).all(),
            users=db.query(User)
            .filter(User.is_active == True)  # noqa: E712
            .order_by(User.display_name.asc(), User.email.asc())
            .all(),
            mgmt_statuses=MGMT_STATUSES,
            visitor_offline=chat.visitor_offline(conv),
        )
    return page_ctx(request, "web_chat", **ctx)


@router.get("/web-chat")
def inbox(request: Request, db: Session = Depends(get_db),
          user=Depends(chat_current_user)):
    return templates.TemplateResponse(
        request, "web_chat/console.html", _console_context(request, db, user)
    )


@router.get("/web-chat/unsubscribe")
def unsubscribe(id: int = 0, sig: str = "", db: Session = Depends(get_db)):
    """Public one-click opt-out for offline chat emails (HMAC)."""
    from fastapi.responses import HTMLResponse

    conv = db.get(WebChatConversation, id) if id else None
    if conv is None or not chat.verify_unsubscribe_token(id, sig):
        return HTMLResponse("<p>Invalid unsubscribe link.</p>", status_code=400)
    conv.email_opt_out = True
    db.add(conv)
    db.commit()
    return HTMLResponse(
        "<p>You have been unsubscribed from GNKER chat follow-up "
        "emails. You can still chat with us on gnker.com any time.</p>"
    )


@router.get("/web-chat/{conversation_id}")
def thread(conversation_id: int, request: Request,
           db: Session = Depends(get_db), user=Depends(chat_current_user)):
    conv = db.get(WebChatConversation, conversation_id)
    if conv is None:
        return RedirectResponse(url="/web-chat", status_code=303)
    return templates.TemplateResponse(
        request, "web_chat/console.html",
        _console_context(request, db, user, selected=conv),
    )


@router.post("/web-chat/{conversation_id}/reply")
def agent_reply(
    request: Request,
    conversation_id: int,
    body: str = Form(""),
    auto_translate: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(chat_current_user),
):
    conv = db.get(WebChatConversation, conversation_id)
    if conv is None:
        return RedirectResponse(url="/web-chat", status_code=303)
    body = body.strip()[: chat.MAX_MESSAGE_CHARS]
    if body and conv.status == STATUS_OPEN:
        sent_body = body
        original = ""
        if auto_translate == "1" and contains_cjk(body):
            target = chat.conversation_language(db, conv) or "en"
            if target != "zh":
                from app.services.translation import (
                    TranslateError,
                    translate_text,
                )

                try:
                    sent_body = translate_text(db, body, target)
                except TranslateError:
                    return templates.TemplateResponse(
                        request, "web_chat/console.html",
                        _console_context(
                            request, db, user, selected=conv,
                            error="自动翻译失败，消息未发送。请重试，或关掉自动翻译改用英文直发。",
                            draft=body,
                        ),
                    )
                original = body
        msg = chat.add_message(db, conv, SENDER_AGENT, sent_body)
        if original:
            msg.original_body = original
        conv.needs_human = True
        db.commit()
        # Offline continuity: visitor gone + email left -> also email.
        result = chat.maybe_email_offline_reply(db, conv, sent_body)
        if result == "sent":
            return RedirectResponse(
                url=with_queue(
                    f"/web-chat/{conversation_id}?ok=offline-emailed",
                    request, QUEUE_KEYS),
                status_code=303,
            )
    return RedirectResponse(
        url=with_queue(f"/web-chat/{conversation_id}", request,
                       QUEUE_KEYS),
        status_code=303,
    )


@router.post("/web-chat/{conversation_id}/close")
def agent_close(request: Request, conversation_id: int, db: Session = Depends(get_db)):
    conv = db.get(WebChatConversation, conversation_id)
    if conv is not None and conv.status == STATUS_OPEN:
        chat.close_conversation(db, conv)
        db.commit()
    return RedirectResponse(
        url=with_queue(f"/web-chat/{conversation_id}", request,
                       QUEUE_KEYS),
        status_code=303,
    )


# ---- Conversation management ----

@router.post("/web-chat/{conversation_id}/status")
def set_status(request: Request, conversation_id: int, status: str = Form(""),
               db: Session = Depends(get_db)):
    from fastapi.responses import PlainTextResponse

    conv = db.get(WebChatConversation, conversation_id)
    if conv is None:
        return PlainTextResponse("会话不存在", status_code=404)
    if status not in MGMT_STATUSES:
        return PlainTextResponse("状态无效", status_code=400)
    conv.mgmt_status = status
    conv.status = STATUS_CLOSED if status == "done" else STATUS_OPEN
    db.add(conv)
    db.commit()
    return RedirectResponse(url=with_queue(f"/web-chat/{conversation_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/web-chat/{conversation_id}/assign")
def assign(request: Request, conversation_id: int, assigned_user_id: str = Form(""),
           db: Session = Depends(get_db)):
    from fastapi.responses import PlainTextResponse

    conv = db.get(WebChatConversation, conversation_id)
    if conv is None:
        return PlainTextResponse("会话不存在", status_code=404)
    raw = (assigned_user_id or "").strip()
    if raw in ("", "0"):
        conv.assigned_user_id = None
    else:
        try:
            target = db.get(User, int(raw))
        except ValueError:
            target = None
        if target is None or not target.is_active:
            return PlainTextResponse("指派人无效", status_code=400)
        conv.assigned_user_id = target.id
    db.add(conv)
    db.commit()
    return RedirectResponse(url=with_queue(f"/web-chat/{conversation_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/web-chat/{conversation_id}/snooze")
def snooze(request: Request, conversation_id: int, option: str = Form("tomorrow"),
           db: Session = Depends(get_db)):
    from fastapi.responses import PlainTextResponse

    conv = db.get(WebChatConversation, conversation_id)
    if conv is None:
        return PlainTextResponse("会话不存在", status_code=404)
    try:
        conv.snoozed_until = attention.snooze_until(option)
    except ValueError:
        return PlainTextResponse("稍后处理选项无效", status_code=400)
    db.add(conv)
    db.commit()
    return RedirectResponse(url=with_queue(f"/web-chat/{conversation_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/web-chat/{conversation_id}/note")
def save_note(request: Request, conversation_id: int, internal_note: str = Form(""),
              db: Session = Depends(get_db)):
    conv = db.get(WebChatConversation, conversation_id)
    if conv is not None:
        conv.internal_note = internal_note or ""
        db.add(conv)
        db.commit()
    return RedirectResponse(url=with_queue(f"/web-chat/{conversation_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/web-chat/{conversation_id}/link")
def link_person(request: Request, conversation_id: int, person_id: int = Form(...),
                db: Session = Depends(get_db)):
    conv = db.get(WebChatConversation, conversation_id)
    person = db.get(Person, person_id)
    if conv is not None and person is not None:
        conv.person_id = person.id
        conv.company_id = person.company_id
        if person.email and not conv.visitor_email:
            conv.visitor_email = person.email
        chat.grade_lead(db, conv)
        db.add(conv)
        db.commit()
    return RedirectResponse(url=with_queue(f"/web-chat/{conversation_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/web-chat/{conversation_id}/summary-draft")
def summary_draft(request: Request, conversation_id: int,
                  db: Session = Depends(get_db),
                  user=Depends(chat_current_user)):
    """AI-draft the session summary; staff confirms before send."""
    conv = db.get(WebChatConversation, conversation_id)
    if conv is None:
        return RedirectResponse(url="/web-chat", status_code=303)
    try:
        draft = chat.draft_summary(db, conv)
        error = ""
    except Exception as exc:  # noqa: BLE001
        draft, error = "", f"摘要起草失败：{exc}"
    return templates.TemplateResponse(
        request, "web_chat/console.html",
        _console_context(request, db, user, selected=conv, error=error,
                         summary_draft=draft),
    )


@router.post("/web-chat/{conversation_id}/summary-send")
def summary_send(request: Request, conversation_id: int, body: str = Form(""),
                 db: Session = Depends(get_db)):
    """Send the staff-confirmed summary email (never auto-sent)."""
    from datetime import datetime

    conv = db.get(WebChatConversation, conversation_id)
    if conv is None or not conv.visitor_email or not body.strip():
        return RedirectResponse(
            url=with_queue(
                f"/web-chat/{conversation_id}?ok=summary-skipped",
                request, QUEUE_KEYS),
            status_code=303,
        )
    try:
        from app.services.mail_send import default_from_account, send_mail

        account = default_from_account(db)
        if account is None:
            raise RuntimeError("no mail account")
        send_mail(
            db, account, [conv.visitor_email], [],
            f"Summary of our GNKER chat [WC-{conv.id}]",
            body.strip(), track=False,
        )
        conv.summary_sent_at = datetime.utcnow()
        db.add(conv)
        db.commit()
        ok = "summary-sent"
    except Exception as exc:  # noqa: BLE001
        print(f"[web_chat] summary email failed: {exc}", flush=True)
        db.rollback()
        ok = "summary-failed"
    return RedirectResponse(
        url=with_queue(f"/web-chat/{conversation_id}?ok={ok}",
                       request, QUEUE_KEYS),
        status_code=303,
    )




@router.get("/api/workbench/unread-counts")
def unread_counts(
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Lightweight poll target for voice alerts (25s interval).

    Returns unread website-chat and mail counts plus the language
    label of the newest unread item in each, so the workbench can
    announce e.g. 「有新的网站聊天，德语客户」. Login required;
    counts reuse the same queries as the nav badges.
    """
    from app.models import Message, MessageDirection

    chat_unread = chat.unread_visitor_count(db)
    latest_chat = (
        db.query(WebChatMessage)
        .filter(
            WebChatMessage.sender == SENDER_VISITOR,
            WebChatMessage.is_read == False,  # noqa: E712
        )
        .order_by(WebChatMessage.id.desc())
        .first()
    )
    chat_lang = ""
    if latest_chat is not None:
        conv = db.get(WebChatConversation, latest_chat.conversation_id)
        if conv is not None:
            chat_lang = language_name(
                chat.conversation_language(db, conv)
            )
    mail_query = db.query(Message).filter(
        Message.direction == MessageDirection.INCOMING,
        Message.is_read == False,  # noqa: E712
        Message.is_deleted == False,  # noqa: E712
    )
    mail_unread = mail_query.count()
    latest_mail = mail_query.order_by(Message.id.desc()).first()
    mail_lang = ""
    if latest_mail is not None:
        from app.routers.mail import _ensure_language

        code = _ensure_language(db, latest_mail)
        mail_lang = language_name("" if code == "unknown" else code)
    needs_human = (
        db.query(WebChatConversation)
        .filter(
            WebChatConversation.needs_human == True,  # noqa: E712
            WebChatConversation.status == STATUS_OPEN,
        )
        .count()
    )
    return {
        "web_chat_unread": chat_unread,
        "web_chat_needs_human": needs_human,
        "mail_unread": mail_unread,
        "latest_chat_lang": chat_lang,
        "latest_mail_lang": mail_lang,
    }

