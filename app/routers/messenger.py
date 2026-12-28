"""Messenger module — Page inbox three-pane console (Meta Platform).

The webhook (GET/POST /api/messenger/webhook) is public: Meta calls
it directly, so it is listed in PUBLIC_PATHS in app/main.py. GET
answers the hub.challenge when hub.verify_token matches the token
stored in app_settings (accounts page); POST verifies
X-Hub-Signature-256 against the shared Meta App Secret (same secret
as WhatsApp — same app, resolve_app_secret) before anything is
stored. Every other route requires login; account management is
admin-only.
"""

import hashlib
import hmac
import json
from datetime import datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import Company, Opportunity, Person, User
from app.models.messenger import (
    CONVERSATION_STATUS_LABELS,
    CONVERSATION_STATUSES,
    MessengerAccount,
    MessengerMessage,
)
from app.rendering import templates
from app.services.profile_rail import build_profile_rail
from app.routers.common import (
    page_ctx,
    paginate_list,
    queue_neighbors,
    queue_qs,
    with_queue,
)

QUEUE_KEYS = ("account_id", "status", "mine", "q", "unread",
              "overdue", "page", "per_page")
from app.services import attention, messenger_api
from app.services.auth import get_admin_user, get_current_user
from app.services.messenger_sync import (
    WAITING_ALERT_HOURS,
    WindowClosedError,
    conversation_visible_to,
    ensure_verify_token,
    get_or_create_conversation,
    get_verify_token,
    list_conversations,
    mark_conversation_read,
    masked_token,
    process_webhook_payload,
    regenerate_verify_token,
    save_credentials,
    send_text_message,
    test_connection,
    window_status,
)
from app.services.whatsapp_sync import resolve_app_secret

router = APIRouter(tags=["messenger"])


def _not_visible():
    return PlainTextResponse("会话不存在或无权查看", status_code=404)


# ---- Webhook (public) ----

def _signature_ok(
    raw: bytes, signature: str | None, db: Session | None = None
) -> bool:
    """HMAC-SHA256 of the raw body against the App Secret (shared
    with WhatsApp). No secret configured -> reject everything."""
    secret = resolve_app_secret(db)
    if not secret:
        return False
    if not signature or not signature.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature[len("sha256="):])


@router.get("/api/messenger/webhook")
def webhook_verify(request: Request):
    # Meta sends hub.mode / hub.verify_token / hub.challenge as
    # dotted query names — read them from the query string directly.
    from app.database import SessionLocal

    params = dict(request.query_params)
    mode = params.get("hub.mode", "")
    token = params.get("hub.verify_token", "")
    challenge = params.get("hub.challenge", "")
    db = SessionLocal()
    try:
        stored = get_verify_token(db)
    finally:
        db.close()
    if mode == "subscribe" and token and stored and hmac.compare_digest(
        token, stored
    ):
        # Plain text, not JSON — Meta expects the raw challenge back.
        return PlainTextResponse(challenge, status_code=200)
    return PlainTextResponse("forbidden", status_code=403)


@router.post("/api/messenger/webhook")
async def webhook_receive(request: Request):
    raw = await request.body()
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        if not _signature_ok(
            raw, request.headers.get("X-Hub-Signature-256"), db
        ):
            return JSONResponse(
                {"detail": "invalid signature"}, status_code=403
            )
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return JSONResponse({"detail": "invalid json"}, status_code=400)
        process_webhook_payload(db, payload)
    finally:
        db.close()
    # Always 200 after verification: a failed parse must not trigger
    # Meta's multi-day retry loop for a payload that will never parse.
    return JSONResponse({"ok": True})


# ---- Console context ----

def _list_context(
    request: Request,
    db: Session,
    user,
    account_id: int | None = None,
    status: str | None = None,
    mine: int | None = None,
    q: str | None = None,
    unread: int | None = None,
    overdue: int | None = None,
) -> dict:
    """Left-pane conversation list context (three-pane console)."""
    accounts = (
        db.query(MessengerAccount).order_by(MessengerAccount.id.asc()).all()
    )
    filter_account = (
        db.get(MessengerAccount, account_id) if account_id else None
    )
    status_filter = status if status in CONVERSATION_STATUSES else None
    mine_filter = bool(mine)
    unread_filter = bool(unread)
    overdue_filter = bool(overdue)
    search_q = (q or "").strip()
    all_conversations = list_conversations(
        db, filter_account.id if filter_account else None
    )
    counts = {"all": len(all_conversations), "mine": 0,
              "unread_convs": 0, "unread_total": 0, "overdue": 0}
    for entry in all_conversations:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
        if entry["unread"]:
            counts["unread_convs"] += 1
            counts["unread_total"] += entry["unread"]
        if entry.get("waiting_overdue"):
            counts["overdue"] += 1
        if entry["conversation"].assigned_user_id == user.id:
            counts["mine"] += 1
    filtered = all_conversations
    if status_filter:
        filtered = [e for e in filtered if e["status"] == status_filter]
    if mine_filter:
        filtered = [
            e
            for e in filtered
            if e["conversation"].assigned_user_id == user.id
        ]
    if unread_filter:
        filtered = [e for e in filtered if e["unread"]]
    if overdue_filter:
        filtered = [e for e in filtered if e.get("waiting_overdue")]
    if search_q:
        needle = search_q.lower()

        def _matches(entry) -> bool:
            haystacks = [
                entry["psid"],
                entry["customer_name"] or "",
                entry["person"].name if entry["person"] else "",
                entry["company"].name if entry["company"] else "",
            ]
            return any(needle in h.lower() for h in haystacks)

        filtered = [e for e in filtered if _matches(e)]
    pagination = paginate_list(filtered, request)

    def _chip(label, count, overrides, active, alert=False):
        return {"label": label, "count": count, "active": active,
                "alert": alert,
                "href": with_queue("/messenger", request, QUEUE_KEYS,
                                   overrides)}

    # Data strip: only what the status tabs do not already count
    # (unread / waiting-overdue), clickable to filter the queue.
    queue_strip = [
        _chip("未读会话", counts["unread_convs"],
              {"unread": "1", "overdue": None, "page": None},
              unread_filter, alert=True),
        _chip(f"超时{WAITING_ALERT_HOURS}h+", counts["overdue"],
              {"overdue": "1", "unread": None, "page": None},
              overdue_filter, alert=True),
    ]
    return dict(
        accounts=accounts,
        filter_account=filter_account,
        conversations=pagination.items,
        pagination=pagination,
        status_filter=status_filter,
        mine_filter=mine_filter,
        unread_filter=unread_filter,
        overdue_filter=overdue_filter,
        search_q=search_q,
        counts=counts,
        queue_qs=queue_qs(request, QUEUE_KEYS),
        queue_strip=queue_strip,
        queue_order=[f"/messenger/{e['account_id']}/{e['psid']}"
                     for e in filtered],
        conversation_status_labels=CONVERSATION_STATUS_LABELS,
        waiting_alert_hours=WAITING_ALERT_HOURS,
    )


def _detail_context(
    db: Session,
    account: MessengerAccount,
    psid: str,
    error: str = "",
    ok: str = "",
) -> dict:
    conversation = get_or_create_conversation(db, account.id, psid)
    messages = (
        db.query(MessengerMessage)
        .filter(
            MessengerMessage.account_id == account.id,
            MessengerMessage.psid == psid,
        )
        .order_by(
            func.coalesce(
                MessengerMessage.sent_at, MessengerMessage.created_at
            ).desc(),
            MessengerMessage.id.desc(),
        )
        .limit(100)
        .all()
    )
    # Latest 100, shown oldest -> newest.
    messages.reverse()
    person = (
        db.get(Person, conversation.person_id)
        if conversation.person_id
        else None
    )
    company = (
        db.get(Company, conversation.company_id)
        if conversation.company_id
        else None
    )
    if company is None and person is not None:
        company = db.get(Company, person.company_id)
    open_, until = window_status(db, account.id, psid)
    people = db.query(Person).order_by(Person.name.asc()).limit(200).all()
    users = (
        db.query(User)
        .filter(User.is_active == True)  # noqa: E712
        .order_by(User.display_name.asc(), User.email.asc())
        .all()
    )
    profile_opportunities = []
    if company is not None:
        profile_opportunities = (
            db.query(Opportunity)
            .filter(Opportunity.company_id == company.id)
            .order_by(Opportunity.updated_at.desc(), Opportunity.id.desc())
            .limit(5)
            .all()
        )
    customer_name = (
        person.name if person else (conversation.customer_name or "")
    )
    return dict(
        account=account,
        psid=psid,
        conversation=conversation,
        conversation_statuses=CONVERSATION_STATUSES,
        conversation_status_labels=CONVERSATION_STATUS_LABELS,
        users=users,
        messages=messages,
        person=person,
        company=company,
        customer_name=customer_name,
        profile_opportunities=profile_opportunities,
        profile_rail=build_profile_rail(
            db,
            company.id if company else None,
            person.id if person else None,
        ),
        rail_next=f"/messenger/{account.id}/{psid}",
        recent_messages=list(reversed(messages[-5:])),
        window_open=open_,
        window_until=until,
        people=people,
        error=error,
        ok=ok,
    )


def _console_context(
    request: Request,
    db: Session,
    user,
    selected_account: MessengerAccount | None = None,
    selected_psid: str = "",
    error: str = "",
    ok: str = "",
) -> dict:
    """Three-pane console: list + optional selected chat (plain
    links + server render, same pattern as the WhatsApp console)."""
    params = request.query_params

    def _int_or_none(value):
        try:
            return int(value) if value else None
        except (TypeError, ValueError):
            return None

    ctx = _list_context(
        request,
        db,
        user,
        account_id=_int_or_none(params.get("account_id")),
        status=params.get("status"),
        mine=_int_or_none(params.get("mine")),
        q=params.get("q"),
        unread=_int_or_none(params.get("unread")),
        overdue=_int_or_none(params.get("overdue")),
    )
    ctx["selected"] = None
    if selected_account is not None and selected_psid:
        ctx.update(
            _detail_context(
                db, selected_account, selected_psid, error=error, ok=ok
            )
        )
        ctx["selected"] = (selected_account.id, selected_psid)
        ctx["rail_next"] = with_queue(
            f"/messenger/{selected_account.id}/{selected_psid}",
            request, QUEUE_KEYS)
        ctx["rail_source"] = "Messenger"
        prev_href, next_href = queue_neighbors(
            ctx.pop("queue_order", []),
            f"/messenger/{selected_account.id}/{selected_psid}",
            request, QUEUE_KEYS,
            ctx["pagination"].per_page if ctx.get("pagination") else 20,
        )
        ctx.update(queue_prev=prev_href, queue_next=next_href,
                   queue_prev_label="上一会话",
                   queue_next_label="下一会话")
    else:
        ctx.pop("queue_order", None)
        ctx.update(error=error, ok=ok)
    return page_ctx(request, "messenger", **ctx)


@router.get("/messenger")
def chat_list_page(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return templates.TemplateResponse(
        request,
        "messenger/console.html",
        _console_context(request, db, user),
    )


@router.get("/messenger/{account_id}/{psid}")
def chat_detail_page(
    request: Request,
    account_id: int,
    psid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    account = db.get(MessengerAccount, account_id)
    if account is None:
        return RedirectResponse(url="/messenger", status_code=303)
    if not conversation_visible_to(db, account.id, psid, user):
        return _not_visible()
    # Opening a conversation marks it read (counter + flags).
    mark_conversation_read(db, account.id, psid)
    return templates.TemplateResponse(
        request,
        "messenger/console.html",
        _console_context(request, db, user, account, psid),
    )


@router.post("/messenger/{account_id}/{psid}/send")
def send_message(
    request: Request,
    account_id: int,
    psid: str,
    body: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    account = db.get(MessengerAccount, account_id)
    if account is None:
        return RedirectResponse(url="/messenger", status_code=303)
    if not conversation_visible_to(db, account.id, psid, user):
        return _not_visible()

    def _error(message: str):
        return templates.TemplateResponse(
            request,
            "messenger/console.html",
            _console_context(request, db, user, account, psid, error=message),
            status_code=400,
        )

    try:
        send_text_message(db, account, psid, body)
    except (WindowClosedError, messenger_api.MessengerApiError) as exc:
        return _error(str(exc))
    return RedirectResponse(
        url=with_queue(f"/messenger/{account.id}/{psid}", request,
                       QUEUE_KEYS),
        status_code=303,
    )


# ---- Conversation management (assign / status / note / link) ----

def _management_conversation(
    db: Session, account_id: int, psid: str, user=None
):
    account = db.get(MessengerAccount, account_id)
    if account is None:
        return None
    if not conversation_visible_to(db, account.id, psid, user):
        return None
    return get_or_create_conversation(db, account.id, psid)


@router.post("/messenger/{account_id}/{psid}/assign")
def assign_conversation(
    request: Request,
    account_id: int,
    psid: str,
    assigned_user_id: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    conversation = _management_conversation(db, account_id, psid, user)
    if conversation is None:
        return PlainTextResponse("会话不存在或无权查看", status_code=404)
    raw = (assigned_user_id or "").strip()
    if raw in ("", "0"):
        conversation.assigned_user_id = None
    else:
        try:
            target_id = int(raw)
        except ValueError:
            return PlainTextResponse("指派人无效", status_code=400)
        target = db.get(User, target_id)
        if target is None or not target.is_active:
            return PlainTextResponse("指派人无效", status_code=400)
        conversation.assigned_user_id = target.id
    conversation.updated_at = datetime.utcnow()
    db.add(conversation)
    db.commit()
    return RedirectResponse(
        url=with_queue(f"/messenger/{account_id}/{psid}", request,
                       QUEUE_KEYS),
        status_code=303,
    )


@router.post("/messenger/{account_id}/{psid}/status")
def set_conversation_status(
    request: Request,
    account_id: int,
    psid: str,
    status: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    conversation = _management_conversation(db, account_id, psid, user)
    if conversation is None:
        return PlainTextResponse("会话不存在或无权查看", status_code=404)
    if status not in CONVERSATION_STATUSES:
        return PlainTextResponse("状态无效", status_code=400)
    conversation.status = status
    conversation.updated_at = datetime.utcnow()
    db.add(conversation)
    db.commit()
    return RedirectResponse(
        url=with_queue(f"/messenger/{account_id}/{psid}", request,
                       QUEUE_KEYS),
        status_code=303,
    )


@router.post("/messenger/{account_id}/{psid}/note")
def save_conversation_note(
    request: Request,
    account_id: int,
    psid: str,
    internal_note: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    conversation = _management_conversation(db, account_id, psid, user)
    if conversation is None:
        return PlainTextResponse("会话不存在或无权查看", status_code=404)
    conversation.internal_note = internal_note or ""
    conversation.updated_at = datetime.utcnow()
    db.add(conversation)
    db.commit()
    return RedirectResponse(
        url=with_queue(f"/messenger/{account_id}/{psid}", request,
                       QUEUE_KEYS),
        status_code=303,
    )


@router.post("/messenger/{account_id}/{psid}/snooze")
def snooze_conversation(
    request: Request,
    account_id: int,
    psid: str,
    option: str = Form("tomorrow"),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    conversation = _management_conversation(db, account_id, psid, user)
    if conversation is None:
        return PlainTextResponse("会话不存在或无权查看", status_code=404)
    try:
        conversation.snoozed_until = attention.snooze_until(option)
    except ValueError:
        return PlainTextResponse("稍后处理选项无效", status_code=400)
    conversation.updated_at = datetime.utcnow()
    db.add(conversation)
    db.commit()
    return RedirectResponse(url=with_queue(f"/messenger/{account_id}/{psid}", request, QUEUE_KEYS), status_code=303)


@router.post("/messenger/{account_id}/{psid}/link")
def link_conversation(
    request: Request,
    account_id: int,
    psid: str,
    person_id: int = Form(...),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    conversation = _management_conversation(db, account_id, psid, user)
    if conversation is None:
        return PlainTextResponse("会话不存在或无权查看", status_code=404)
    person = db.get(Person, person_id)
    if person is not None:
        conversation.person_id = person.id
        conversation.company_id = person.company_id
        if not conversation.customer_name:
            conversation.customer_name = person.name
        conversation.updated_at = datetime.utcnow()
        db.add(conversation)
        db.commit()
    return RedirectResponse(
        url=with_queue(f"/messenger/{account_id}/{psid}", request,
                       QUEUE_KEYS),
        status_code=303,
    )


# ---- Accounts (admin settings) ----
#
# NOTE: /messenger/accounts must be registered before
# /messenger/{account_id}/{psid} would swallow it — it cannot (the
# detail route needs two path segments), but keep the settings
# routes together here for readability. FastAPI matches in
# registration order; "accounts" is not an int, so no clash anyway.

def _accounts_context(
    request: Request, db: Session, error: str = "", ok: str = ""
) -> dict:
    accounts = (
        db.query(MessengerAccount).order_by(MessengerAccount.id.asc()).all()
    )
    for account in accounts:
        account.token_masked = masked_token(account)
    base = (settings.uploads_base_url or "").rstrip("/")
    callback_url = (
        f"{base}/api/messenger/webhook" if base else "/api/messenger/webhook"
    )
    return page_ctx(
        request,
        "messenger",
        accounts=accounts,
        webhook_callback_url=callback_url,
        # Admin-only page: the verify token is shown in full so the
        # owner can paste it into the Meta app setup.
        verify_token=ensure_verify_token(db),
        app_secret_configured=bool(resolve_app_secret(db)),
        error=error,
        ok=ok,
    )


@router.get("/messenger/accounts")
def accounts_page(
    request: Request,
    saved: str = "",
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    ok = "设置已保存。" if saved == "1" else ""
    return templates.TemplateResponse(
        request,
        "messenger/accounts.html",
        _accounts_context(request, db, ok=ok),
    )


@router.post("/messenger/accounts")
def add_account(
    request: Request,
    page_id: str = Form(...),
    page_name: str = Form(""),
    access_token_value: str = Form(...),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    pid = (page_id or "").strip()
    error = ""
    if not pid:
        error = "请填写主页 ID（Page ID）"
    elif not access_token_value.strip():
        error = "请填写 Page 访问令牌"
    elif (
        db.query(MessengerAccount)
        .filter(MessengerAccount.page_id == pid)
        .first()
        is not None
    ):
        error = "这个主页已经加过了"
    if error:
        return templates.TemplateResponse(
            request,
            "messenger/accounts.html",
            _accounts_context(request, db, error=error),
            status_code=400,
        )
    account = MessengerAccount(
        page_id=pid, page_name=(page_name or "").strip()
    )
    db.add(account)
    db.flush()
    save_credentials(
        db, account, {"access_token": access_token_value.strip()}
    )
    db.commit()
    return templates.TemplateResponse(
        request,
        "messenger/accounts.html",
        _accounts_context(
            request,
            db,
            ok="主页已保存。点「测试连接」确认令牌可用，再到 Meta 后台订阅 webhook。",
        ),
    )


@router.post("/messenger/accounts/{account_id}/token")
def update_account_token(
    request: Request,
    account_id: int,
    access_token_value: str = Form(""),
    page_name: str = Form(""),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    """Replace the Page token (empty field keeps the stored one —
    the mask is never written back) and/or the display label."""
    account = db.get(MessengerAccount, account_id)
    if account is None:
        return RedirectResponse(url="/messenger/accounts", status_code=303)
    if (page_name or "").strip():
        account.page_name = page_name.strip()
    if access_token_value.strip():
        save_credentials(
            db, account, {"access_token": access_token_value.strip()}
        )
    db.add(account)
    db.commit()
    return RedirectResponse(url="/messenger/accounts?saved=1", status_code=303)


@router.post("/messenger/accounts/{account_id}/test")
def test_account_connection(
    request: Request,
    account_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    """Owner-triggered connection test (GET page info)."""
    account = db.get(MessengerAccount, account_id)
    if account is None:
        return RedirectResponse(url="/messenger/accounts", status_code=303)
    try:
        info = test_connection(db, account)
    except messenger_api.MessengerApiError as exc:
        return templates.TemplateResponse(
            request,
            "messenger/accounts.html",
            _accounts_context(request, db, error=str(exc)),
            status_code=400,
        )
    return templates.TemplateResponse(
        request,
        "messenger/accounts.html",
        _accounts_context(
            request,
            db,
            ok=f"连接正常：主页「{info.get('name') or account.page_name}」"
            f"（ID {info.get('id') or account.page_id}）。",
        ),
    )


@router.post("/messenger/accounts/verify-token/regenerate")
def regenerate_verify_token_endpoint(
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    regenerate_verify_token(db)
    return RedirectResponse(url="/messenger/accounts?saved=1", status_code=303)
