"""Visitor stats page — GA4 + Search Console + nginx log (port of the
WagNest admin panel's /visitors section).

Admin only. GA4 and Search Console are connected per provider via
OAuth (the same Google client as Gmail, but with their own redirect
URIs — see app/config.py). The page degrades gracefully when a source
is not connected yet: it shows a "not connected" state and never 500s.
The nginx log syncs on page open (same pattern as the WagNest panel)
plus a manual refresh button; when the log file is absent (not created
or not mounted into the container yet) the log section renders as
"not connected" instead of failing.
"""

import hashlib
import hmac
import secrets
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.rendering import templates
from app.routers.common import page_ctx
from app.services import ga4 as ga4_api
from app.services import ga4_sync, gsc_sync, logstats
from app.services import gsc as gsc_api
from app.services.auth import current_user_from_request, get_admin_user

router = APIRouter(tags=["visitors"])

RANGE_DAYS = {"7d": 7, "30d": 30, "90d": 90}


# ---- OAuth state (same HMAC-signed pattern as app/routers/mail.py) ----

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


def _check_account(email: str) -> str:
    """The GA4 property and the Search Console property both live under
    the business Google account. Authorizing with any other account
    would connect an empty property, so reject it with a plain message
    instead of storing a useless token."""
    email = (email or "").strip().lower()
    want = settings.google_analytics_email.strip().lower()
    if want and email != want:
        return f"登录的 Google 账号是 {email}，不是 {want}，请用正确的账号授权"
    return ""


# ---- Page ----

@router.get("/visitors")
def visitors_page(
    request: Request,
    range_: str = "7d",
    ok: str = "",
    error: str = "",
    db: Session = Depends(get_db),
    admin=Depends(get_admin_user),
):
    days = RANGE_DAYS.get(range_, 7)

    # --- Nginx log (sync on open; a missing file is a "not connected"
    # state, never a 500) ---
    parse_error = ""
    log_available = True
    try:
        logstats.sync_log(db)
    except FileNotFoundError as e:
        log_available = False
        parse_error = (
            f"日志文件还不存在：{settings.visitor_log_path}。"
            "需要在服务器上给 www.gnker.com 加独立访问日志，并把 /var/log/nginx "
            "以只读方式挂载进工作台容器，日志统计才会开始。"
        )
    except Exception as e:
        parse_error = f"日志同步失败：{e}"
    stats = logstats.get_range_stats(db, days)

    # --- GA4 (last `days` days) ---
    from app.services import service_account

    sa_email = service_account.get_config(db).get("email", "")
    ga4_connected = ga4_sync.is_connected(db)
    ga4_report = None
    ga4_error = ""
    ga4_email = ""
    if ga4_connected:
        ga4_email = ga4_sync.get_credentials(db).get("email", "")
        try:
            ga4_report = ga4_sync.get_report(db, days)
        except ga4_api.GA4ApiError as e:
            ga4_error = f"GA4 数据暂时不可用：{e}"
            ga4_report = ga4_sync.get_cached_report(db, days)

    # --- Search Console (follows the page range) ---
    gsc_connected = gsc_sync.is_connected(db)
    gsc_report = None
    gsc_error = ""
    gsc_email = ""
    if gsc_connected:
        gsc_email = gsc_sync.get_credentials(db).get("email", "")
        try:
            gsc_report = gsc_sync.get_report(db, days)
        except gsc_api.GSCApiError as e:
            gsc_error = f"Search Console 数据暂时不可用：{e}"
            gsc_report = gsc_sync.get_cached_report(db, days)

    return templates.TemplateResponse(
        request,
        "visitors.html",
        page_ctx(
            request,
            "visitors",
            range_=range_,
            ok=ok,
            error=error,
            parse_error=parse_error,
            log_available=log_available,
            log_path=settings.visitor_log_path,
            stats=stats,
            last_parse=logstats.get_last_parse(db),
            country_names=logstats.COUNTRY_NAMES,
            google_configured=bool(settings.google_client_id and settings.google_client_secret),
            google_analytics_email=settings.google_analytics_email,
            ga4_connected=ga4_connected,
            ga4_report=ga4_report,
            ga4_error=ga4_error,
            ga4_email=ga4_email,
            sa_email=sa_email,
            ga4_property_id=settings.ga4_property_id,
            ga4_measurement_id="G-8Q874CL4CJ",
            gsc_connected=gsc_connected,
            gsc_report=gsc_report,
            gsc_error=gsc_error,
            gsc_email=gsc_email,
            gsc_site_url=settings.gsc_site_url,
        ),
    )


@router.post("/visitors/sync")
def visitors_sync(
    range_: str = Form("7d"),
    db: Session = Depends(get_db),
    admin=Depends(get_admin_user),
):
    try:
        res = logstats.sync_log(db)
        msg = f"同步完成，本次解析 {res['lines']} 行，新增 {res['pv']} 次浏览"
        return RedirectResponse(
            url=f"/visitors?range_={range_}&ok={quote(msg)}", status_code=303
        )
    except Exception as e:
        return RedirectResponse(
            url=f"/visitors?range_={range_}&error={quote(f'同步失败：{e}')}",
            status_code=303,
        )


# ---- GA4 OAuth ----

@router.get("/visitors/ga4/connect")
def ga4_connect(
    request: Request,
    db: Session = Depends(get_db),
    admin=Depends(get_admin_user),
):
    if not settings.google_client_id or not settings.google_client_secret:
        return RedirectResponse(
            url="/visitors?error=" + quote(
                "服务器还没配置 Google OAuth（需要 GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET）"
            ),
            status_code=303,
        )
    state = _oauth_state()
    resp = RedirectResponse(url=ga4_api.build_auth_url(state), status_code=303)
    resp.set_cookie("ga4_oauth_state", state, max_age=600, httponly=True, samesite="lax", path="/")
    return resp


@router.get("/auth/google/ga4/callback")
def ga4_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    db: Session = Depends(get_db),
):
    # Public in the auth middleware (the OAuth round-trip goes through
    # the user's browser); check the session here, like the Gmail
    # callback. Only an admin may connect GA4.
    user = current_user_from_request(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)
    if not user.is_admin:
        return RedirectResponse(url="/visitors", status_code=303)
    if error or not code or not _oauth_state_ok(state):
        return RedirectResponse(url="/visitors", status_code=303)
    if state != request.cookies.get("ga4_oauth_state"):
        return RedirectResponse(url="/visitors", status_code=303)
    try:
        tokens = ga4_api.exchange_code(code)
        if not tokens.get("refresh_token"):
            return RedirectResponse(
                url="/visitors?error=" + quote(
                    "Google 没有返回 refresh token（这个账号之前已经授权过）。"
                    "请先在 Google 账号设置里撤销对本应用的授权，再重新连接。"
                ),
                status_code=303,
            )
        email = ga4_api.get_token_email(tokens["access_token"])
    except ga4_api.GA4ApiError:
        return RedirectResponse(url="/visitors", status_code=303)
    account_error = _check_account(email)
    if account_error:
        return RedirectResponse(
            url="/visitors?error=" + quote(account_error), status_code=303
        )
    ga4_sync.save_credentials(db, email, tokens["refresh_token"], settings.ga4_property_id)
    resp = RedirectResponse(
        url="/visitors?ok=" + quote("GA4 已连接，正在拉取数据"), status_code=303
    )
    resp.delete_cookie("ga4_oauth_state", path="/")
    return resp


@router.post("/visitors/ga4/refresh")
def ga4_refresh(
    range_: str = Form("7d"),
    db: Session = Depends(get_db),
    admin=Depends(get_admin_user),
):
    if not ga4_sync.is_connected(db):
        return RedirectResponse(url="/visitors", status_code=303)
    days = RANGE_DAYS.get(range_, 7)
    try:
        ga4_sync.get_report(db, days, force=True)
        return RedirectResponse(
            url=f"/visitors?range_={range_}&ok=" + quote("GA4 数据已刷新"),
            status_code=303,
        )
    except ga4_api.GA4ApiError as e:
        return RedirectResponse(
            url=f"/visitors?range_={range_}&error=" + quote(f"GA4 刷新失败：{e}"),
            status_code=303,
        )


@router.post("/visitors/ga4/disconnect")
def ga4_disconnect(
    db: Session = Depends(get_db),
    admin=Depends(get_admin_user),
):
    ga4_sync.clear_credentials(db)
    return RedirectResponse(url="/visitors", status_code=303)


# ---- Search Console OAuth ----

@router.get("/visitors/gsc/connect")
def gsc_connect(
    request: Request,
    db: Session = Depends(get_db),
    admin=Depends(get_admin_user),
):
    if not settings.google_client_id or not settings.google_client_secret:
        return RedirectResponse(
            url="/visitors?error=" + quote(
                "服务器还没配置 Google OAuth（需要 GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET）"
            ),
            status_code=303,
        )
    state = _oauth_state()
    resp = RedirectResponse(url=gsc_api.build_auth_url(state), status_code=303)
    resp.set_cookie("gsc_oauth_state", state, max_age=600, httponly=True, samesite="lax", path="/")
    return resp


@router.get("/auth/google/gsc/callback")
def gsc_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    db: Session = Depends(get_db),
):
    # Same public-callback pattern as GA4 above.
    user = current_user_from_request(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)
    if not user.is_admin:
        return RedirectResponse(url="/visitors", status_code=303)
    if error or not code or not _oauth_state_ok(state):
        return RedirectResponse(url="/visitors", status_code=303)
    if state != request.cookies.get("gsc_oauth_state"):
        return RedirectResponse(url="/visitors", status_code=303)
    try:
        tokens = gsc_api.exchange_code(code)
        if not tokens.get("refresh_token"):
            return RedirectResponse(
                url="/visitors?error=" + quote(
                    "Google 没有返回 refresh token（这个账号之前已经授权过）。"
                    "请先在 Google 账号设置里撤销对本应用的授权，再重新连接。"
                ),
                status_code=303,
            )
        email = gsc_api.get_token_email(tokens["access_token"])
    except gsc_api.GSCApiError:
        return RedirectResponse(url="/visitors", status_code=303)
    account_error = _check_account(email)
    if account_error:
        return RedirectResponse(
            url="/visitors?error=" + quote(account_error), status_code=303
        )
    gsc_sync.save_credentials(db, email, tokens["refresh_token"], settings.gsc_site_url)
    resp = RedirectResponse(
        url="/visitors?ok=" + quote("Search Console 已连接，正在拉取数据"),
        status_code=303,
    )
    resp.delete_cookie("gsc_oauth_state", path="/")
    return resp


@router.post("/visitors/gsc/refresh")
def gsc_refresh(
    range_: str = Form("7d"),
    db: Session = Depends(get_db),
    admin=Depends(get_admin_user),
):
    if not gsc_sync.is_connected(db):
        return RedirectResponse(url="/visitors", status_code=303)
    days = RANGE_DAYS.get(range_, 7)
    try:
        gsc_sync.get_report(db, days, force=True)
        return RedirectResponse(
            url=f"/visitors?range_={range_}&ok=" + quote("Search Console 数据已刷新"),
            status_code=303,
        )
    except gsc_api.GSCApiError as e:
        return RedirectResponse(
            url=f"/visitors?range_={range_}&error=" + quote(f"Search Console 刷新失败：{e}"),
            status_code=303,
        )


@router.post("/visitors/gsc/disconnect")
def gsc_disconnect(
    db: Session = Depends(get_db),
    admin=Depends(get_admin_user),
):
    gsc_sync.clear_credentials(db)
    return RedirectResponse(url="/visitors", status_code=303)
