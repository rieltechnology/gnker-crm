"""FastAPI entrypoint.

Serves the workbench pages (Jinja2) and the JSON APIs. Static assets are
plain CSS/JS with Chart.js loaded from a CDN — no Node build step.

Every route except /login, /setup, /health, /auth/google/callback,
/auth/google/ga4/callback, /auth/google/gsc/callback,
/api/sourcing/collect and /api/collect/ping (token-authenticated collector
endpoints), /api/inquiries (token-authenticated website inquiry intake)
and /static requires a signed session cookie (see
app/services/sessions.py). Unauthenticated page visits redirect to /login;
API calls get a 401.
"""

import base64
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from app.api import dashboard as dashboard_api
from app.config import settings as app_settings
from app.database import SessionLocal
from app.models import (
    Message,
    MessengerConversation,
    WebChatMessage,
    WhatsappMessage,
)
from app.models.mail import MessageDirection
from app.rendering import templates
from app.routers import (
    acquisition,
    agnes,
    auth,
    companies,
    documents,
    engagement,
    exports,
    functional,
    help,
    internal_chat,
    inquiries,
    library,
    links,
    mail,
    messenger,
    misc,
    opportunities,
    ownership,
    people,
    platform_export,
    product_assets,
    products,
    profile_rail,
    quote_requests,
    quotes,
    reports,
    samples,
    search,
    settings,
    sourcing,
    tasks,
    trends,
    web_chat,
    whatsapp,
    whatsapp_qr,
    workflows,
    visitors,
    workbench,
)
from app.services.auth import current_user_from_request
from app.services import functional as _functional_service  # noqa: F401  (soft-delete filter)
from app.services import permissions, site_context
from app.services.sequence_replies import count_unread_sequence_replies
from app.services.pipeline import ensure_stuck_followup_tasks, pipeline_overview
from app.services.warmup_mail import count_non_warmup_unread

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title=app_settings.app_name)

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

PUBLIC_PATHS = {"/login", "/setup", "/health", "/robots.txt",
                 "/brand/logo.png", "/brand/icon-192.png",
                 "/brand/icon-512.png", "/sw.js",
                 "/auth/google/callback",
                 "/auth/google/ga4/callback", "/auth/google/gsc/callback",
                 "/api/sourcing/collect", "/api/collect/ping",
                 "/api/inquiries", "/api/quote-requests", "/api/quote-models", "/web-chat/unsubscribe",
                 "/api/whatsapp/webhook",
                 "/api/whatsapp-qr/events",
                 "/api/messenger/webhook",
                 "/acquisition/unsubscribe"}
PUBLIC_PREFIXES = ("/static", "/api/web-chat", "/track/open/", "/q/")


class AuthMiddleware(BaseHTTPMiddleware):
    """Attach request.state.user and enforce login on protected routes."""

    async def dispatch(self, request, call_next):
        path = request.url.path
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
            return await call_next(request)
        db = SessionLocal()
        site_token = None
        user_token = None
        try:
            user = current_user_from_request(request, db)
            # S1 multi-site: resolve current site, filter every query.
            try:
                current_site, sites = site_context.resolve_current(
                    db, user, request.cookies.get(site_context.COOKIE_NAME)
                )
            except Exception:
                current_site, sites = 1, []
            request.state.current_site_id = current_site
            user_token = permissions.set_current_user(user)
            request.state.accessible_sites = sites
            site_token = site_context.set_current_site(current_site)
            # Unread inbox mail for the sidebar badge on every page,
            # with warm-up pool mail left out so the badge means
            # "real mail waiting" (the inbox list still shows warm-up
            # mail, labelled, with its own counts). Best-effort: a
            # failure here must never break the page being loaded.
            try:
                unread_inbox = (
                    db.query(Message)
                    .filter(
                        Message.folder == "INBOX",
                        Message.is_read == False,  # noqa: E712
                        Message.is_deleted == False,  # noqa: E712
                    )
                    .all()
                )
                request.state.mail_unread_total = count_non_warmup_unread(
                    unread_inbox
                )
            except Exception:
                request.state.mail_unread_total = 0
            # Unread replies to sent outreach-sequence emails, for the
            # sidebar badge on the "开发信回信" entry. Same best-effort
            # pattern as the mail badge above.
            try:
                request.state.sequence_replies_unread_total = (
                    count_unread_sequence_replies(db)
                )
            except Exception:
                request.state.sequence_replies_unread_total = 0
            # Total unread WhatsApp messages, for the sidebar badge.
            # Same best-effort pattern as the mail badge above.
            # Compare with the enum MEMBER, not the string "incoming":
            # the Postgres enum labels are the member names (INCOMING),
            # so a raw "incoming" string matches nothing on Postgres
            # (SQLite stores the value, which is why tests did not
            # catch this — the badge stayed empty on the live server).
            try:
                request.state.whatsapp_unread_total = (
                    db.query(WhatsappMessage)
                    .filter(
                        WhatsappMessage.direction == MessageDirection.INCOMING,
                        WhatsappMessage.is_read == False,  # noqa: E712
                    )
                    .count()
                )
            except Exception:
                request.state.whatsapp_unread_total = 0
            # Unread website-chat visitor messages, for the sidebar
            # badge on the "网站聊天" entry. Same best-effort pattern.
            try:
                request.state.web_chat_unread_total = (
                    db.query(WebChatMessage)
                    .filter(
                        WebChatMessage.sender == "visitor",
                        WebChatMessage.is_read == False,  # noqa: E712
                    )
                    .count()
                )
            except Exception:
                request.state.web_chat_unread_total = 0
            # Unread Messenger messages (sum of conversation unread
            # counters), for the sidebar badge. Same best-effort
            # pattern as the badges above.
            try:
                from sqlalchemy import func as _func

                request.state.messenger_unread_total = (
                    db.query(
                        _func.coalesce(
                            _func.sum(MessengerConversation.unread_count), 0
                        )
                    ).scalar()
                    or 0
                )
            except Exception:
                request.state.messenger_unread_total = 0
            # Unread WhatsApp QR alt-account messages (sum of
            # conversation counters), for the drawer entry badge.
            try:
                from sqlalchemy import func as _func2

                from app.models.whatsapp_qr import (
                    WhatsappQrConversation as _WQC,
                )

                request.state.whatsapp_qr_unread_total = (
                    db.query(
                        _func2.coalesce(_func2.sum(_WQC.unread), 0)
                    ).scalar()
                    or 0
                )
            except Exception:
                request.state.whatsapp_qr_unread_total = 0
            # Pending quote requests, for the sidebar badge.
            try:
                from app.models.quote_request import QuoteRequest as _QR

                request.state.quote_requests_pending = (
                    db.query(_QR).filter(_QR.status == "pending").count()
                )
            except Exception:
                request.state.quote_requests_pending = 0
        finally:
            db.close()
        request.state.user = user
        try:
            if (
                user is not None
                and getattr(user, "is_readonly", False)
                and request.method not in ("GET", "HEAD", "OPTIONS")
                and path not in ("/logout", "/account/password")
            ):
                return JSONResponse(
                    {"detail": "readonly account"}, status_code=403
                )
            if user is None:
                if path.startswith("/api/"):
                    return JSONResponse({"detail": "login required"}, status_code=401)
                return RedirectResponse(url=f"/login?next={path}", status_code=303)
            return await call_next(request)
        finally:
            if site_token is not None:
                site_context.reset_current_site(site_token)
            if user_token is not None:
                permissions.reset_current_user(user_token)


app.add_middleware(AuthMiddleware)

# CORS for the website inquiry intake only: the gnker.com form posts
# cross-origin to /api/inquiries. Any other origin gets no CORS headers.
# Added after AuthMiddleware so it runs outermost and answers the
# OPTIONS preflight before auth sees it.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://gnker.com", "https://www.gnker.com"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Api-Token"],
)


class NoIndexMiddleware(BaseHTTPMiddleware):
    """Keep the private CRM out of search indexes.

    The login page was crawled and flagged as duplicate content in
    Google Search Console (2026-12-16): /login and /login?next=/
    served identical 200s with no robots controls. The whole app is
    private, so every response carries X-Robots-Tag: noindex and
    /robots.txt disallows all crawling.
    """

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response


# Added last so it runs outermost and stamps every response,
# including auth redirects and CORS preflights.
app.add_middleware(NoIndexMiddleware)


_LOGO_PNG: bytes | None = None


@app.get("/brand/logo.png", include_in_schema=False)
async def brand_logo():
    """GNKER logo for the sidebar / login page / favicon.

    Stored as base64 text (app/static/img/gnker-logo-icon.png.b64,
    same pattern as the company seal) because snapshot pushes only
    carry UTF-8 files — a binary PNG cannot ride the manifest.
    Decoded once and cached in-process; long browser cache.
    """
    global _LOGO_PNG
    if _LOGO_PNG is None:
        raw = (BASE_DIR / "static" / "img" / "gnker-logo-icon.png.b64")
        _LOGO_PNG = base64.b64decode(raw.read_text(encoding="utf-8"))
    return Response(
        content=_LOGO_PNG,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=604800"},
    )


_ICON_PNG: dict[int, bytes] = {}


@app.get("/brand/icon-{size}.png", include_in_schema=False)
async def brand_icon(size: int):
    """PWA icons (192/512) for the installable workbench.

    Same base64-text storage as the logo (snapshot pushes are
    UTF-8 only). Only the two generated sizes exist.
    """
    if size not in (192, 512):
        return Response(status_code=404)
    if size not in _ICON_PNG:
        raw = (BASE_DIR / "static" / "img" / f"gnker-icon-{size}.png.b64")
        _ICON_PNG[size] = base64.b64decode(raw.read_text(encoding="utf-8"))
    return Response(
        content=_ICON_PNG[size],
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    """Root-scoped service worker for the PWA shell cache.

    Served from / so its scope covers the whole workbench; the
    script itself only caches the manifest and brand icons.
    """
    script = (BASE_DIR / "static" / "sw.js").read_text(encoding="utf-8")
    return Response(
        content=script,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache",
                 "Service-Worker-Allowed": "/"},
    )


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    return PlainTextResponse("User-agent: *\nDisallow: /\n")

@app.post("/site/switch")
async def site_switch(request: Request):
    """Topbar site switcher: set cookie after access check."""
    from fastapi.responses import RedirectResponse as _RR

    form = await request.form()
    wanted = str(form.get("site_id") or "")
    nxt = str(form.get("next") or "/")
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"
    user = getattr(request.state, "user", None)
    db = SessionLocal()
    try:
        _current, sites = site_context.resolve_current(db, user, wanted)
        allowed = {str(s.id) for s in sites}
        if wanted == site_context.ALL_SITES and getattr(user, "is_admin", False):
            value = wanted
        elif wanted in allowed:
            value = wanted
        else:
            value = str(_current or 1)
    finally:
        db.close()
    resp = _RR(url=nxt, status_code=303)
    resp.set_cookie(site_context.COOKIE_NAME, value, max_age=60 * 60 * 24 * 365,
                    httponly=True, samesite="lax")
    return resp


app.include_router(auth.router)
app.include_router(dashboard_api.router)
app.include_router(agnes.router)
for module in (
    exports,
    functional,
    help,
    internal_chat,
    companies,
    people,
    opportunities,
    quotes,
    documents,
    samples,
    search,
    tasks,
    links,
    trends,
    sourcing,
    inquiries,
    library,
    products,
    product_assets,
    profile_rail,
    quote_requests,
    reports,
    platform_export,
    settings,
    mail,
    web_chat,
    whatsapp,
    whatsapp_qr,
    messenger,
    acquisition,
    misc,
    ownership,
    engagement,
    functional,
    internal_chat,
    workflows,
    visitors,
    workbench,
):
    app.include_router(module.router)


@app.get("/health")
def health():
    return {"status": "ok", "app": app_settings.app_name}


@app.get("/")
def index():
    # /today is the single home (batch2 2026-12-28); /dashboard is
    # demoted to 流水线分析 under 数据.
    return RedirectResponse(url="/today")


@app.get("/dashboard")
def dashboard_page(request: Request):
    # Pipeline overview strip: what sits at each stage of the line
    # (获客 → 触达 → 询盘 → 报价 → 样品 → 成交) and what is stuck.
    # Best-effort: the KPI cards below load from the API either way.
    pipeline = {"stages": [], "stuck": [], "stuck_total": 0}
    db = SessionLocal()
    try:
        # Stuck deals become follow-up tasks before the strip counts.
        ensure_stuck_followup_tasks(db)
        pipeline = pipeline_overview(
            db,
            mail_unread=getattr(request.state, "mail_unread_total", 0),
            replies_unread=getattr(
                request.state, "sequence_replies_unread_total", 0
            ),
        )
    except Exception:
        pass
    finally:
        db.close()
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "company_name": app_settings.company_name,
            "app_name": app_settings.app_name,
            "active": "dashboard",
            "current_user": getattr(request.state, "user", None),
            "pipeline": pipeline,
        },
    )
