"""Mail module — inbox, accounts, compose, send (phase 3).

Accounts are connected by the user in the UI: Gmail via OAuth 2.0,
other mailboxes via IMAP/SMTP. Credentials are encrypted in the
database (see app/services/crypto.py) and never leave the server.
"""

import hashlib
import hmac
import json
import re
import secrets

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import (
    MailAccount,
    MailProvider,
    Message,
    MessageDirection,
    Opportunity,
    Person,
    Quote,
    Company,
)
from app.models.product_asset import ProductAsset, ProductAssetType
from app.rendering import templates
from app.services.profile_rail import build_profile_rail
from app.routers.common import (
    page_ctx,
    paginate_list,
    paginate_query,
    queue_neighbors,
    queue_qs,
    with_queue,
)

QUEUE_KEYS = ("account_id", "folder", "q", "hide_warmup", "unread",
              "page", "per_page")
from app.services import attention, gmail as gmail_api
from app.services import imap_client
from app.services.auth import (
    current_user_from_request,
    get_admin_user,
    get_current_user,
)
from app.services.mail_parse import sanitize_html
from app.services.crypto import decrypt_str, encrypt_str
from app.services import product_assets as asset_service
from app.services import mail_tracking
from app.services.mail_send import default_from_account, send_mail
from app.services.sequence_replies import (
    count_unread_sequence_replies,
    sequence_reply_messages,
)
from app.services.warmup_mail import is_warmup_message, warmup_ids
from app.services.mail_sync import (
    get_credentials,
    mark_all_read,
    mark_message_read,
    restore_message,
    save_credentials,
    sync_account,
    trash_message,
)
from app.services.quote_pdf import build_quote_pdf

router = APIRouter(tags=["mail"])

FOLDERS = [("INBOX", "收件箱"), ("Sent", "已发送"), ("Trash", "垃圾箱"), ("Spam", "垃圾邮件")]


# ---- Helpers ----

def _oauth_state() -> str:
    raw = secrets.token_urlsafe(16)
    sig = hmac.new(settings.secret_key.encode(), raw.encode(), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def _oauth_state_ok(state: str | None) -> bool:
    if not state or "." not in state:
        return False
    raw, sig = state.split(".", 1)
    want = hmac.new(settings.secret_key.encode(), raw.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, want)


def _folder_counts(db: Session, account_id: int) -> dict:
    counts = {}
    for folder, _ in FOLDERS:
        if folder == "Trash":
            total = (
                db.query(Message)
                .filter(Message.account_id == account_id, Message.is_deleted == True)  # noqa: E712
                .count()
            )
            unread = 0
        else:
            base = db.query(Message).filter(
                Message.account_id == account_id,
                Message.folder == folder,
                Message.is_deleted == False,  # noqa: E712
            )
            total = base.count()
            unread = base.filter(Message.is_read == False).count()  # noqa: E712
        counts[folder] = {"total": total, "unread": unread}
    return counts


def _list_messages(db: Session, account_id: int, folder: str, q: str):
    query = db.query(Message).filter(Message.account_id == account_id)
    if folder == "Trash":
        query = query.filter(Message.is_deleted == True)  # noqa: E712
    else:
        query = query.filter(Message.folder == folder, Message.is_deleted == False)  # noqa: E712
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Message.subject.ilike(like))
            | (Message.sender.ilike(like))
            | (Message.recipients.ilike(like))
        )
    return query.order_by(Message.received_at.desc().nulls_last(), Message.id.desc())


def _ensure_language(db: Session, message: Message) -> str:
    """Detected source-language code, cached on the row.

    Text rules only (app/services/language.py) — no AI quota. The
    sentinel "unknown" is cached too so list renders never recompute;
    the label shows 未知语言 rather than guessing.
    """
    if message.detected_language:
        return message.detected_language
    from app.services.language import detect_from_text
    from app.services.mail_translate import mail_body_text

    code = detect_from_text(
        f"{message.subject or ''}\n{mail_body_text(message)[:2000]}"
    )
    message.detected_language = code or "unknown"
    db.commit()
    return message.detected_language


# ---- Inbox (three-pane console, mail batch 2026-12-22) ----
# /mail and /mail/{id} render the same console: left list, center
# selected message, right customer profile (mirrors the WhatsApp
# console). Send logic and the reply-from rule are untouched — reply
# still goes through /mail/compose exactly as before.

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def _contact_email(message: Message) -> str:
    raw = (
        message.sender
        if message.direction == MessageDirection.INCOMING
        else message.recipients
    ) or ""
    m = _EMAIL_RE.search(raw)
    return m.group(0).lower() if m else ""


def _snippet(message: Message) -> str:
    text = message.body_text or ""
    if not text and message.body_html:
        text = re.sub(r"<[^>]+>", " ", message.body_html)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:90]


def _mail_console_ctx(
    db: Session,
    request: Request,
    account_id: int | None = None,
    folder: str = "INBOX",
    q: str = "",
    hide_warmup: int = 0,
    unread: int = 0,
    selected: Message | None = None,
    error: str = "",
) -> dict:
    accounts = db.query(MailAccount).order_by(MailAccount.id.asc()).all()
    account = None
    if selected is not None:
        account = db.get(MailAccount, selected.account_id)
    if account is None and account_id:
        account = db.get(MailAccount, account_id)
    if account is None and accounts:
        # Default to the account named by MAIL_DEFAULT_FROM, else sales@
        # (the mailbox the user actually works in), else the first
        # account. NOTE: default_from_account() is not used here — its
        # own "first account that can send" fallback would win over
        # sales@ whenever the configured address has no account.
        # (2026-11-28: the first account by id is dsarewkopmn@gmail.com,
        # which is not the working mailbox.)
        account = (
            db.query(MailAccount)
            .filter(MailAccount.email == settings.mail_default_from)
            .first()
            or next((a for a in accounts if a.email == "sales@gnker.com"), None)
            or accounts[0]
        )
    if folder not in [f for f, _ in FOLDERS]:
        folder = "INBOX"
    messages = []
    counts = {}
    total_unread = 0
    pagination = None
    warmup_total = 0
    warmup_unread = 0
    page_warmup_ids = set()
    queue_order = []
    if account is not None:
        counts = _folder_counts(db, account.id)
        total_unread = sum(c["unread"] for c in counts.values())
        # Warm-up pool mail shares the INBOX with real mail; label it
        # (and optionally hide it) so genuine replies are not buried.
        # Counts cover the current folder/search view.
        folder_messages = _list_messages(db, account.id, folder, q.strip()).all()
        folder_warmup_ids = warmup_ids(folder_messages)
        warmup_total = len(folder_warmup_ids)
        warmup_unread = sum(
            1 for m in folder_messages if m.id in folder_warmup_ids and not m.is_read
        )
        visible = folder_messages
        if hide_warmup:
            visible = [m for m in visible if m.id not in folder_warmup_ids]
        if unread:
            visible = [m for m in visible if not m.is_read]
        queue_order = [f"/mail/{m.id}" for m in visible]
        if hide_warmup or unread:
            pagination = paginate_list(visible, request)
        else:
            # Was .limit(100): the inbox now pages like every other list
            # (20/page, folder counts and the unread badge are unaffected —
            # they are computed separately above).
            pagination = paginate_query(
                _list_messages(db, account.id, folder, q.strip()), request
            )
        messages = pagination.items
        page_warmup_ids = warmup_ids(messages)
    from app.services.language import language_name

    lang_names = {
        m.id: language_name(
            "" if _ensure_language(db, m) == "unknown"
            else m.detected_language
        )
        for m in messages
        if m.direction == MessageDirection.INCOMING
    }
    # Thread sizes for the rows on this page (same account, not deleted).
    thread_counts = {}
    thread_ids = {m.thread_id for m in messages if m.thread_id}
    if account is not None and thread_ids:
        rows = (
            db.query(Message.thread_id, func.count(Message.id))
            .filter(
                Message.account_id == account.id,
                Message.thread_id.in_(thread_ids),
                Message.is_deleted == False,  # noqa: E712
            )
            .group_by(Message.thread_id)
            .all()
        )
        thread_counts = {tid: n for tid, n in rows}
    ctx = dict(
        accounts=accounts,
        account=account,
        folder=folder,
        folders=FOLDERS,
        counts=counts,
        total_unread=total_unread,
        messages=messages,
        pagination=pagination,
        q=q or "",
        hide_warmup=bool(hide_warmup),
        unread_filter=bool(unread),
        queue_qs=queue_qs(request, QUEUE_KEYS),
        warmup_total=warmup_total,
        warmup_unread=warmup_unread,
        warmup_ids=page_warmup_ids,
        lang_names=lang_names,
        snippets={m.id: _snippet(m) for m in messages},
        attention_map={
            m.id: attention.classify(
                status="pending" if m.direction == MessageDirection.INCOMING else "done",
                unread=0 if m.is_read else 1,
                last_inbound_at=m.received_at or m.created_at,
                last_inbound_text=f"{m.subject or ''} {(m.body_text or '')[:300]}",
                snoozed_until=m.snoozed_until,
            )
            for m in messages
        },
        thread_counts=thread_counts,
        tracking_enabled=mail_tracking.tracking_enabled(db),
        selected=selected,
        message=selected,
        error=error,
        # Legacy rows may hold unsanitised HTML; always render the
        # whitelist-cleaned copy, never the raw stored body.
        body_html_safe=sanitize_html(selected.body_html) if selected else "",
        thread=[],
        attachments=[],
        lang_name="",
        contact_email="",
        profile_company=None,
        profile_person=None,
        profile_opps=[],
        recent_mail=[],
        profile_rail=None,
        rail_next="/mail",
        reply_from_account=None,
        reply_to_addr="",
        reply_subject="",
        reply_quotes=[],
        reply_asset_groups=[],
    )
    if selected is not None:
        if selected.thread_id:
            ctx["thread"] = (
                db.query(Message)
                .filter(
                    Message.account_id == selected.account_id,
                    Message.thread_id == selected.thread_id,
                    Message.is_deleted == False,  # noqa: E712
                )
                .order_by(
                    Message.received_at.asc().nulls_last(), Message.id.asc()
                )
                .all()
            )
        lang_code = _ensure_language(db, selected)
        ctx["lang_name"] = language_name(
            "" if lang_code == "unknown" else lang_code
        )
        try:
            ctx["attachments"] = json.loads(selected.attachments_json or "[]")
        except ValueError:
            ctx["attachments"] = []
        contact_email = _contact_email(selected)
        ctx["contact_email"] = contact_email
        person = (
            db.get(Person, selected.person_id) if selected.person_id else None
        )
        if person is None and contact_email:
            person = (
                db.query(Person)
                .filter(func.lower(Person.email) == contact_email)
                .first()
            )
        company = (
            db.get(Company, selected.company_id)
            if selected.company_id
            else None
        )
        if company is None and person is not None:
            company = db.get(Company, person.company_id)
        ctx["profile_person"] = person
        ctx["profile_company"] = company
        ctx["profile_rail"] = build_profile_rail(
            db,
            company.id if company else None,
            person.id if person else None,
        )
        ctx["rail_next"] = with_queue(f"/mail/{selected.id}", request, QUEUE_KEYS)
        ctx["rail_source"] = "邮件"
        # Inline reply (owner 2026-12-23): reply in place, no compose
        # jump. Same send endpoint/logic; reply-from rule unchanged —
        # mail to sales@mail.gnker.com is answered from sales@gnker.com.
        from app.models import ProductAssetType as _PAT
        reply_from = account
        if account is not None and account.email == "sales@mail.gnker.com":
            reply_from = (
                db.query(MailAccount)
                .filter(MailAccount.email == "sales@gnker.com")
                .first()
                or account
            )
        subj = selected.subject or ""
        if subj and not subj.lower().startswith("re:"):
            subj = "Re: " + subj
        ctx["reply_from_account"] = reply_from
        ctx["reply_to_addr"] = (
            selected.sender
            if selected.direction == MessageDirection.INCOMING
            else selected.recipients
        )
        ctx["reply_subject"] = subj
        ctx["reply_quotes"] = (
            db.query(Quote).order_by(Quote.id.desc()).limit(50).all()
        )
        ctx["reply_asset_groups"] = asset_service.current_asset_groups(
            db, types=(_PAT.DATASHEET, _PAT.CERTIFICATE)
        )
        if company is not None:
            ctx["profile_opps"] = (
                db.query(Opportunity)
                .filter(Opportunity.company_id == company.id)
                .order_by(Opportunity.id.desc())
                .limit(5)
                .all()
            )
        # Recent mail with this contact (any account), newest first.
        conds = []
        if contact_email:
            like = f"%{contact_email}%"
            conds.append(Message.sender.ilike(like))
            conds.append(Message.recipients.ilike(like))
        if person is not None:
            conds.append(Message.person_id == person.id)
        if conds:
            ctx["recent_mail"] = (
                db.query(Message)
                .filter(
                    or_(*conds),
                    Message.id != selected.id,
                    Message.is_deleted == False,  # noqa: E712
                )
                .order_by(
                    Message.received_at.desc().nulls_last(), Message.id.desc()
                )
                .limit(5)
                .all()
            )
    def _chip(label, count, overrides, active, alert=False):
        return {"label": label, "count": count, "active": active,
                "alert": alert,
                "href": with_queue("/mail", request, QUEUE_KEYS,
                                   overrides)}

    inbox_counts = counts.get("INBOX", {"total": 0, "unread": 0})
    # Data strip: inbox-unread + warmup — what folder tabs do not
    # isolate — clickable to filter the queue.
    ctx["queue_strip"] = [
        _chip("收件箱未读", inbox_counts["unread"],
              {"folder": "INBOX", "unread": "1", "page": None},
              folder == "INBOX" and bool(unread), alert=True),
        _chip("预热邮件", warmup_total,
              {"hide_warmup": None if hide_warmup else "1",
               "page": None},
              bool(hide_warmup)),
    ] if account is not None else []
    if selected is not None:
        _prev, _next = queue_neighbors(
            queue_order, f"/mail/{selected.id}", request, QUEUE_KEYS,
            pagination.per_page if pagination else 20)
        ctx.update(queue_prev=_prev, queue_next=_next,
                   queue_prev_label="上一封", queue_next_label="下一封")
    return ctx


@router.get("/mail")
def inbox_page(
    request: Request,
    account_id: int | None = None,
    folder: str = "INBOX",
    q: str = "",
    hide_warmup: int = 0,
    unread: int = 0,
    error: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return templates.TemplateResponse(
        request,
        "mail/console.html",
        page_ctx(
            request,
            "mail",
            **_mail_console_ctx(
                db, request, account_id, folder, q, hide_warmup,
                unread=unread, error=error,
            ),
        ),
    )


# ---- Open tracking pixel (public, no login) ----

@router.get("/track/open/{token}.gif")
def track_open(token: str, request: Request, db: Session = Depends(get_db)):
    """1x1 pixel. Always serves the image — unknown tokens included —
    and never leaks message content."""
    try:
        client_ip = request.client.host if request.client else ""
        mail_tracking.record_open(
            db, token, request.headers.get("user-agent", ""), client_ip
        )
    except Exception:
        db.rollback()
    return Response(
        content=mail_tracking.PIXEL_GIF,
        media_type="image/gif",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


@router.post("/mail/tracking-toggle")
def tracking_toggle(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    mail_tracking.set_tracking_enabled(
        db, not mail_tracking.tracking_enabled(db)
    )
    return RedirectResponse(
        url=with_queue("/mail", request, QUEUE_KEYS), status_code=303)


# ---- Sequence replies (cold-outreach reply monitor) ----

@router.get("/mail/replies")
def sequence_replies_page(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Dedicated "开发信回信" entry: only genuine replies to sent
    outreach-sequence emails (see app/services/sequence_replies.py).
    20/page, same list styling and read-on-open behaviour as the
    inbox — opening a reply from here marks it read via detail_page,
    so the sidebar badge drops. Empty until the first real outreach
    mail goes out, which is expected."""
    messages = sequence_reply_messages(db)
    pagination = paginate_list(messages, request)
    return templates.TemplateResponse(
        request,
        "mail/replies.html",
        page_ctx(
            request,
            "mail_replies",
            messages=pagination.items,
            pagination=pagination,
            total=len(messages),
            unread_replies=count_unread_sequence_replies(db),
        ),
    )


# ---- Accounts ----

@router.get("/mail/accounts")
def accounts_page(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    accounts = db.query(MailAccount).order_by(MailAccount.id.asc()).all()
    return templates.TemplateResponse(
        request,
        "mail/accounts.html",
        page_ctx(
            request,
            "mail",
            accounts=accounts,
            google_configured=bool(settings.google_client_id and settings.google_client_secret),
            google_redirect_uri=settings.google_redirect_uri,
            error="",
            ok="",
        ),
    )


@router.get("/mail/accounts/gmail/connect")
def gmail_connect(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    if not settings.google_client_id or not settings.google_client_secret:
        return RedirectResponse(url="/mail/accounts", status_code=303)
    state = _oauth_state()
    resp = RedirectResponse(url=gmail_api.build_auth_url(state), status_code=303)
    resp.set_cookie("gmail_oauth_state", state, max_age=600, httponly=True, samesite="lax", path="/")
    return resp


@router.get("/auth/google/callback")
def gmail_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    db: Session = Depends(get_db),
):
    # The OAuth round-trip goes through the user's browser; the CRM
    # session cookie is still present, but this route is public in the
    # auth middleware, so check the session here.
    user = current_user_from_request(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)
    if not user.is_admin:
        # Connecting a mailbox is admin-only (same as Messenger
        # accounts); a manager/sales session must not complete OAuth.
        raise HTTPException(status_code=403, detail="仅管理员可连接邮箱账号")
    if error:
        return RedirectResponse(url="/mail/accounts", status_code=303)
    if not code or not _oauth_state_ok(state):
        return RedirectResponse(url="/mail/accounts", status_code=303)
    if state != request.cookies.get("gmail_oauth_state"):
        return RedirectResponse(url="/mail/accounts", status_code=303)
    try:
        tokens = gmail_api.exchange_code(code)
        profile = gmail_api.get_profile(tokens["access_token"])
    except gmail_api.GmailApiError:
        return RedirectResponse(url="/mail/accounts", status_code=303)
    email = (profile.get("emailAddress") or "").strip().lower()
    if not email:
        return RedirectResponse(url="/mail/accounts", status_code=303)
    account = db.query(MailAccount).filter(MailAccount.email == email).first()
    if account is None:
        account = MailAccount(
            name=email.split("@")[0],
            provider=MailProvider.GMAIL,
            email=email,
            can_send=True,
        )
        db.add(account)
        db.flush()
    account.provider = MailProvider.GMAIL
    account.can_send = True
    save_credentials(db, account, tokens)
    db.commit()
    resp = RedirectResponse(url="/mail/accounts", status_code=303)
    resp.delete_cookie("gmail_oauth_state", path="/")
    return resp


@router.post("/mail/accounts/imap")
def imap_create(
    request: Request,
    name: str = Form(...),
    email: str = Form(...),
    imap_host: str = Form(...),
    imap_port: str = Form("993"),
    imap_ssl: str = Form("1"),
    smtp_host: str = Form(...),
    smtp_port: str = Form("465"),
    smtp_ssl: str = Form("1"),
    password: str = Form(...),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    email = email.strip().lower()
    accounts = db.query(MailAccount).order_by(MailAccount.id.asc()).all()
    error = ""
    existing = db.query(MailAccount).filter(MailAccount.email == email).first()
    # An archive placeholder from the Twenty migration carries no
    # credentials: connecting it reuses the row (so its migrated messages
    # stay attached and dedup keeps working). A truly connected account
    # still cannot be added twice.
    if existing is not None and (existing.credentials_encrypted or "").strip():
        error = "这个邮箱已经连接过了"
    if not error and not imap_host.strip():
        error = "请填写 IMAP 服务器地址"
    if not error and not smtp_host.strip():
        error = "请填写 SMTP 服务器地址"
    # Port validation: a non-numeric / out-of-range port used to
    # blow up int() into a 500 after the account row was created.
    imap_port_no = smtp_port_no = None
    if not error:
        try:
            imap_port_no = int(str(imap_port).strip() or 993)
            smtp_port_no = int(str(smtp_port).strip() or 465)
        except (TypeError, ValueError):
            error = "端口必须是数字（IMAP 一般 993，SMTP 一般 465）"
        else:
            if not (1 <= imap_port_no <= 65535):
                error = "IMAP 端口不合法，应在 1–65535 之间（一般 993）"
            elif not (1 <= smtp_port_no <= 65535):
                error = "SMTP 端口不合法，应在 1–65535 之间（一般 465）"
    if error:
        return templates.TemplateResponse(
            request,
            "mail/accounts.html",
            page_ctx(
                request,
                "mail",
                accounts=accounts,
                google_configured=bool(settings.google_client_id and settings.google_client_secret),
                google_redirect_uri=settings.google_redirect_uri,
                error=error,
                ok="",
            ),
            status_code=400,
        )
    if existing is not None:
        # Reconnect an archive placeholder in place (see above).
        account = existing
        account.name = name.strip() or account.name
        account.provider = MailProvider.IMAP_SMTP
        account.can_send = True
    else:
        account = MailAccount(
            name=name.strip() or email.split("@")[0],
            provider=MailProvider.IMAP_SMTP,
            email=email,
            can_send=True,
        )
        db.add(account)
    db.flush()
    save_credentials(
        db,
        account,
        {
            "imap_host": imap_host.strip(),
            "imap_port": imap_port_no,
            "imap_ssl": imap_ssl == "1",
            "smtp_host": smtp_host.strip(),
            "smtp_port": smtp_port_no,
            "smtp_ssl": smtp_ssl == "1",
            "email": email,
            "password": password,
        },
    )
    db.commit()
    return RedirectResponse(url="/mail/accounts", status_code=303)


@router.post("/mail/accounts/{account_id}/test")
def imap_test(
    account_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    account = db.get(MailAccount, account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="not found")
    if account.provider == MailProvider.GMAIL:
        return JSONResponse({"ok": True, "message": "Gmail 账号用 OAuth 连接，无需测试 IMAP"})
    creds = get_credentials(account)
    ok, error = imap_client.test_connection(creds)
    return JSONResponse({"ok": ok, "error": error})


@router.post("/mail/accounts/{account_id}/sync")
def sync_now(
    request: Request,
    account_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    account = db.get(MailAccount, account_id)
    if account is not None:
        try:
            sync_account(db, account)
        except Exception as e:
            account.last_sync_error = str(e)[:500]
            db.add(account)
            db.commit()
    return RedirectResponse(
        url=with_queue("/mail", request, QUEUE_KEYS), status_code=303)


@router.post("/mail/accounts/{account_id}/read-all")
def mark_all_read_page(
    request: Request,
    account_id: int,
    folder: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """一键已读：当前账号全部未读邮件标为已读（所有文件夹）。

    Local state is committed first; the provider write-back inside
    mark_all_read is best-effort and never blocks the redirect.
    """
    account = db.get(MailAccount, account_id)
    undo_token = ""
    if account is not None:
        unread_ids = [m.id for m in db.query(Message).filter(
            Message.account_id == account.id,
            Message.is_read == False).all()]  # noqa: E712
        mark_all_read(db, account)
        if unread_ids:
            from app.services.functional import make_undo
            undo_token = make_undo(db, user, "mail_mark_read",
                                   {"ids": unread_ids},
                                   f"已全部标为已读（{len(unread_ids)} 封）")
    # Keep the whole queue (search/page/filters), not just account.
    _over = {"account_id": account.id} if account else {}
    if folder in [f for f, _ in FOLDERS] and not request.query_params.get("folder"):
        _over["folder"] = folder
    url = with_queue("/mail", request, QUEUE_KEYS, _over or None)
    if undo_token:
        url += ("&" if "?" in url else "?") + f"msg=已全部标为已读&undo={undo_token}"
    return RedirectResponse(url=url, status_code=303)


@router.post("/mail/accounts/{account_id}/delete")
def account_delete(
    account_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = db.get(MailAccount, account_id)
    if account is not None:
        db.query(Message).filter(Message.account_id == account.id).delete()
        db.delete(account)
        db.commit()
    return RedirectResponse(url="/mail/accounts", status_code=303)


# ---- Compose & send ----

@router.get("/mail/compose")
def compose_page(
    request: Request,
    account_id: int | None = None,
    reply_to: int | None = None,
    to: str = "",
    subject: str = "",
    ai: str = "",
    error: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    accounts = db.query(MailAccount).filter(MailAccount.can_send == True).all()  # noqa: E712
    if not accounts:
        return RedirectResponse(url="/mail/accounts", status_code=303)
    account = None
    if account_id:
        account = db.get(MailAccount, account_id)
    reply_msg = None
    if reply_to:
        reply_msg = db.get(Message, reply_to)
        if reply_msg is not None:
            account = db.get(MailAccount, reply_msg.account_id) or account
    if account is None:
        account = default_from_account(db) or accounts[0]
    quotes = db.query(Quote).order_by(Quote.id.desc()).limit(50).all()
    # Channel action group prefill (batch4): ?to=&subject= from a
    # conversation rail; reply_to still wins when present.
    to = to.strip()[:255]
    subject = subject.strip()[:500]
    if reply_msg is not None:
        if reply_msg.direction == MessageDirection.INCOMING:
            to = reply_msg.sender
        else:
            to = reply_msg.recipients
        subject = reply_msg.subject or ""
        if subject and not subject.lower().startswith("re:"):
            subject = "Re: " + subject
    return templates.TemplateResponse(
        request,
        "mail/compose.html",
        page_ctx(
            request,
            "mail",
            accounts=accounts,
            account=account,
            reply_msg=reply_msg,
            to=to,
            subject=subject,
            quotes=quotes,
            asset_groups=asset_service.current_asset_groups(
                db,
                types=(
                    ProductAssetType.DATASHEET,
                    ProductAssetType.CERTIFICATE,
                ),
            ),
            error=error,
            default_from=settings.mail_default_from,
            # ai=1 (from the detail page's "AI 起草回复") auto-drafts the
            # reply on load; the draft lands in the body textarea,
            # editable, and is never sent automatically.
            ai_auto=(ai == "1" and reply_msg is not None),
        ),
    )



def _send_error_url(reply_to: str, msg: str, request=None) -> str:
    """Bounce back to where the user was writing (inline reply on
    the detail page, else compose) with a Chinese error the target
    template actually renders."""
    from urllib.parse import quote as _q

    if reply_to and reply_to.strip().isdigit():
        url = f"/mail/{reply_to.strip()}?error={_q(msg)}"
        if request is not None:
            url = with_queue(url, request, QUEUE_KEYS)
        return url
    return f"/mail/compose?error={_q(msg)}"


def _attach_error_url(reply_to: str, request=None) -> str:
    return _send_error_url(
        reply_to,
        "附件超限：最多 10 个文件，单个不超过 10MB，合计不超过 20MB。"
        "草稿已保留，请调整后重发。",
        request,
    )

@router.post("/mail/send")
async def send_page(
    request: Request,
    account_id: int = Form(...),
    to: str = Form(...),
    cc: str = Form(""),
    subject: str = Form(...),
    body: str = Form(...),
    reply_to: str = Form(""),
    quote_id: str = Form(""),
    asset_ids: list[str] = Form([]),
    files: list[UploadFile] = File([]),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    account = db.get(MailAccount, account_id)
    if account is None or not account.can_send:
        return RedirectResponse(
            url=_send_error_url(reply_to, "发件账号不可用，请换一个可发送的邮箱账号。", request),
            status_code=303,
        )
    to_addrs = [a.strip() for a in to.replace(";", ",").split(",") if a.strip()]
    cc_addrs = [a.strip() for a in cc.replace(";", ",").split(",") if a.strip()]
    if not to_addrs or not subject.strip():
        return RedirectResponse(
            url=_send_error_url(reply_to, "收件人和主题不能为空，请补全后重发。", request),
            status_code=303,
        )
    reply_msg = None
    if reply_to.strip():
        try:
            reply_msg = db.get(Message, int(reply_to.strip()))
        except ValueError:
            reply_msg = None
    quote_pdf = None
    if quote_id.strip():
        try:
            quote = db.get(Quote, int(quote_id.strip()))
        except ValueError:
            quote = None
        if quote is not None:
            opp = db.get(Opportunity, quote.opportunity_id)
            company_name = ""
            person_name = ""
            company_country = ""
            company_website = ""
            if opp is not None:
                company = db.get(Company, opp.company_id)
                if company is not None:
                    company_name = company.name
                    company_country = company.country or ""
                    company_website = company.website or ""
                if opp.person is not None:
                    person_name = opp.person.name
            pdf_bytes = build_quote_pdf(
                quote,
                company_name,
                person_name,
                settings,
                company_country=company_country,
                company_website=company_website,
            )
            quote_pdf = (f"quotation-{quote.quote_number}.pdf", pdf_bytes)
    # Product assets: only current datasheets/certificates may ride
    # along; a stale selection or missing file aborts the send rather
    # than silently dropping the attachment the user picked.
    attachments = []
    # Local uploads: max 10 files, 10MB each, 20MB total. Any breach
    # aborts before sending; the page restores the draft from
    # sessionStorage so typed text is not lost.
    uploads = [f for f in (files or []) if f is not None and f.filename]
    if len(uploads) > 10:
        return RedirectResponse(url=_attach_error_url(reply_to, request), status_code=303)
    total_upload = 0
    for upload in uploads:
        data = await upload.read(10 * 1024 * 1024 + 1)
        if len(data) > 10 * 1024 * 1024:
            return RedirectResponse(url=_attach_error_url(reply_to, request), status_code=303)
        total_upload += len(data)
        if total_upload > 20 * 1024 * 1024:
            return RedirectResponse(url=_attach_error_url(reply_to, request), status_code=303)
        attachments.append(
            (upload.filename, data, upload.content_type or "application/octet-stream")
        )
    seen_asset_ids = set()
    for raw_id in asset_ids or []:
        try:
            asset_id = int(str(raw_id).strip())
        except ValueError:
            return RedirectResponse(
                url=_send_error_url(
                    reply_to,
                    "所选产品资料已不是当前版或文件缺失，邮件未发送。"
                    "请重新选择当前版 Datasheet / 证书。",
                    request,
                ),
                status_code=303,
            )
        if asset_id in seen_asset_ids:
            continue
        seen_asset_ids.add(asset_id)
        asset = db.get(ProductAsset, asset_id)
        if (
            asset is None
            or not asset.is_current
            or asset.asset_type
            not in (ProductAssetType.DATASHEET, ProductAssetType.CERTIFICATE)
        ):
            return RedirectResponse(
                url=_send_error_url(
                    reply_to,
                    "所选产品资料已不是当前版或文件缺失，邮件未发送。"
                    "请重新选择当前版 Datasheet / 证书。",
                    request,
                ),
                status_code=303,
            )
        try:
            data = asset_service.read_asset_bytes(asset)
        except (ValueError, OSError):
            return RedirectResponse(
                url=_send_error_url(
                    reply_to,
                    "所选产品资料已不是当前版或文件缺失，邮件未发送。"
                    "请重新选择当前版 Datasheet / 证书。",
                    request,
                ),
                status_code=303,
            )
        attachments.append((asset.original_filename, data, asset.mime))
    try:
        sent = send_mail(
            db,
            account,
            to_addrs,
            cc_addrs,
            subject.strip(),
            body,
            in_reply_to_msg=reply_msg,
            quote_pdf=quote_pdf,
            attachments=attachments,
        )
    except Exception as exc:
        detail = str(exc).strip()
        msg = "邮件发送失败，草稿已保留，请检查后重发。"
        if detail:
            msg += f"（{detail[:200]}）"
        return RedirectResponse(
            url=_send_error_url(reply_to, msg, request), status_code=303
        )
    return RedirectResponse(
        url=with_queue(f"/mail/{sent.id}", request, QUEUE_KEYS),
        status_code=303)


# ---- Message detail ----

@router.get("/mail/{message_id}")
def detail_page(
    request: Request,
    message_id: int,
    account_id: int | None = None,
    folder: str = "",
    q: str = "",
    hide_warmup: int = 0,
    unread: int = 0,
    error: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    message = db.get(Message, message_id)
    if message is None:
        return RedirectResponse(url="/mail", status_code=303)
    account = db.get(MailAccount, message.account_id)
    # Opening an unread incoming message marks it read (also on the
    # provider — best effort inside mark_message_read).
    if not message.is_read and message.direction == MessageDirection.INCOMING:
        mark_message_read(db, account, message, True)
        db.refresh(message)
    if folder not in [f for f, _ in FOLDERS]:
        folder = "Trash" if message.is_deleted else (message.folder or "INBOX")
    return templates.TemplateResponse(
        request,
        "mail/console.html",
        page_ctx(
            request,
            "mail",
            **_mail_console_ctx(
                db, request, account_id, folder, q, hide_warmup,
                unread=unread, selected=message, error=error,
            ),
        ),
    )


@router.post("/mail/{message_id}/read")
def mark_read_page(
    request: Request,
    message_id: int,
    read: str = Form("1"),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    message = db.get(Message, message_id)
    if message is not None:
        account = db.get(MailAccount, message.account_id)
        mark_message_read(db, account, message, read == "1")
    return RedirectResponse(url=with_queue(f"/mail/{message_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/mail/{message_id}/snooze")
def snooze_page(
    request: Request,
    message_id: int,
    option: str = Form("tomorrow"),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    message = db.get(Message, message_id)
    if message is None:
        return RedirectResponse(url="/mail", status_code=303)
    try:
        message.snoozed_until = attention.snooze_until(option)
    except ValueError:
        return JSONResponse({"detail": "稍后处理选项无效"}, status_code=400)
    db.add(message)
    db.commit()
    return RedirectResponse(url=with_queue(f"/mail/{message_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/mail/{message_id}/delete")
def delete_page(
    request: Request,
    message_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    message = db.get(Message, message_id)
    if message is not None:
        account = db.get(MailAccount, message.account_id)
        trash_message(db, account, message)
    return RedirectResponse(
        url=with_queue("/mail", request, QUEUE_KEYS), status_code=303)


@router.post("/mail/{message_id}/restore")
def restore_page(
    request: Request,
    message_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    message = db.get(Message, message_id)
    if message is not None:
        account = db.get(MailAccount, message.account_id)
        restore_message(db, account, message)
    return RedirectResponse(url=with_queue(f"/mail/{message_id}", request, QUEUE_KEYS), status_code=303)


