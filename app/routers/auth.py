"""Login, first-time setup, logout and user management.

The first admin is created on /setup, which stops working the moment any
user exists. Sessions are HMAC-signed cookies (see
app/services/sessions.py); there is no server-side session store.
"""

import re
import time

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User, UserRole
from app.rendering import templates
from app.routers.common import page_ctx
from app.services.auth import get_admin_user, get_current_user
from app.services.passwords import (
    TOO_LONG_MESSAGE,
    hash_password,
    password_too_long,
    verify_password,
)
from app.services.sessions import COOKIE_NAME, MAX_AGE, make_session_cookie

router = APIRouter(tags=["auth"])

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _is_https(request: Request) -> bool:
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0]
    return request.url.scheme == "https" or forwarded.strip().lower() == "https"


def _set_session(
    resp: RedirectResponse, user: User, request: Request
) -> RedirectResponse:
    resp.set_cookie(
        COOKIE_NAME,
        make_session_cookie(user.id),
        max_age=MAX_AGE,
        httponly=True,
        samesite="lax",
        # Secure whenever the request arrived over HTTPS (directly or
        # via the reverse proxy); plain-HTTP local dev still works.
        secure=_is_https(request),
        path="/",
    )
    return resp


# Login throttle: 10 failures per (IP, email) in 10 minutes locks
# further attempts (even with the right password) until the window
# passes. In-memory — single uvicorn process, same as inquiries.
LOGIN_WINDOW_SECONDS = 600
LOGIN_MAX_FAILURES = 10
_login_failures: dict[tuple[str, str], list[float]] = {}


def _login_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")
    first = forwarded[0].strip() if forwarded else ""
    return first or (request.client.host if request.client else "unknown")


def _login_locked(ip: str, email: str) -> bool:
    now = time.monotonic()
    hits = [t for t in _login_failures.get((ip, email), [])
            if t > now - LOGIN_WINDOW_SECONDS]
    _login_failures[(ip, email)] = hits
    return len(hits) >= LOGIN_MAX_FAILURES


def _record_login_failure(ip: str, email: str) -> None:
    _login_failures.setdefault((ip, email), []).append(time.monotonic())


def _any_user(db: Session) -> bool:
    return db.query(User).first() is not None


# ---- First-time setup ----

@router.get("/setup")
def setup_page(request: Request, db: Session = Depends(get_db)):
    if _any_user(db):
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse(
        request,
        "auth/setup.html",
        page_ctx(request, "setup", error=""),
    )


@router.post("/setup")
def setup_create(
    request: Request,
    email: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(...),
    password2: str = Form(...),
    db: Session = Depends(get_db),
):
    if _any_user(db):
        return RedirectResponse(url="/login", status_code=303)
    email = email.strip().lower()
    error = ""
    if not EMAIL_RE.match(email):
        error = "邮箱格式不对"
    elif len(password) < 8:
        error = "密码至少 8 位"
    elif password_too_long(password):
        error = TOO_LONG_MESSAGE
    elif password != password2:
        error = "两次输入的密码不一致"
    if error:
        return templates.TemplateResponse(
            request,
            "auth/setup.html",
            page_ctx(request, "setup", error=error),
            status_code=400,
        )
    user = User(
        email=email,
        password_hash=hash_password(password),
        display_name=display_name.strip() or email.split("@")[0],
        role=UserRole.ADMIN,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return _set_session(RedirectResponse(url="/dashboard", status_code=303), user, request)


# ---- Login / logout ----

@router.get("/login")
def login_page(request: Request):
    return templates.TemplateResponse(
        request,
        "auth/login.html",
        page_ctx(request, "login", error=""),
    )


@router.post("/login")
def login_submit(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    next: str = Form("/dashboard"),
    db: Session = Depends(get_db),
):
    email = email.strip().lower()
    ip = _login_ip(request)
    if _login_locked(ip, email):
        return templates.TemplateResponse(
            request,
            "auth/login.html",
            page_ctx(
                request, "login",
                error="登录失败次数过多，已暂时锁定，请 10 分钟后再试",
            ),
            status_code=429,
        )
    user = db.query(User).filter(User.email == email).first()
    if user is None or not user.is_active or not verify_password(password, user.password_hash):
        _record_login_failure(ip, email)
        return templates.TemplateResponse(
            request,
            "auth/login.html",
            page_ctx(request, "login", error="邮箱或密码不对，或者账号已被停用"),
            status_code=401,
        )
    _login_failures.pop((ip, email), None)
    from app.services.permissions import log_audit
    log_audit(db, user, "login", "user", user.id, "",
              request.client.host if request.client else "")
    target = next if next.startswith("/") and not next.startswith("//") else "/dashboard"
    return _set_session(RedirectResponse(url=target, status_code=303), user, request)


@router.get("/logout")
def logout(request: Request):
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME, path="/", secure=_is_https(request),
                       httponly=True, samesite="lax")
    return resp


# ---- Change own password (any logged-in user) ----

@router.get("/account/password")
def password_page(
    request: Request,
    user: User = Depends(get_current_user),
):
    return templates.TemplateResponse(
        request,
        "auth/password.html",
        page_ctx(request, "password", error="", success=""),
    )


@router.post("/account/password")
def password_change(
    request: Request,
    current_password: str = Form(""),
    password: str = Form(""),
    password2: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # Re-fetch in this handler's session: the Depends user belongs to a
    # different session and committing on it would not persist here.
    db_user = db.get(User, user.id)
    error = ""
    if db_user is None or not verify_password(current_password, db_user.password_hash):
        error = "当前密码不对"
    elif len(password) < 8:
        error = "新密码至少 8 位"
    elif password_too_long(password):
        error = TOO_LONG_MESSAGE
    elif password != password2:
        error = "两次输入的新密码不一致"
    if error:
        return templates.TemplateResponse(
            request,
            "auth/password.html",
            page_ctx(request, "password", error=error, success=""),
            status_code=400,
        )
    db_user.password_hash = hash_password(password)
    db.commit()
    # The session cookie signs the user id only, so it stays valid — the
    # user remains logged in after changing the password.
    return templates.TemplateResponse(
        request,
        "auth/password.html",
        page_ctx(request, "password", error="", success="密码已修改，当前登录保持有效。"),
    )


# ---- User management (admin only) ----

@router.get("/users")
def users_page(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    users = db.query(User).order_by(User.id.asc()).all()
    from app.services.app_settings import get_setting
    from app.services.permissions import assignment_mode
    cmap = get_setting(db, "assignment_country_map") or ""
    try:
        import json as _json
        cmap = "\n".join(f"{k}={v}" for k, v in _json.loads(cmap or "{}").items())
    except Exception:
        cmap = ""
    return templates.TemplateResponse(
        request,
        "users/list.html",
        page_ctx(request, "users", users=users, error="", success="",
                 assignment_mode=assignment_mode(db),
                 assignment_country_map=cmap),
    )


@router.post("/users/new")
def users_create(
    request: Request,
    email: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(...),
    role: str = Form("member"),
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    email = email.strip().lower()
    error = ""
    if not EMAIL_RE.match(email):
        error = "邮箱格式不对"
    elif len(password) < 8:
        error = "密码至少 8 位"
    elif password_too_long(password):
        error = TOO_LONG_MESSAGE
    elif db.query(User).filter(User.email == email).first():
        error = "这个邮箱已经有账号了"
    if error:
        users = db.query(User).order_by(User.id.asc()).all()
        return templates.TemplateResponse(
            request,
            "users/list.html",
            page_ctx(request, "users", users=users, error=error, success=""),
            status_code=400,
        )
    user = User(
        email=email,
        password_hash=hash_password(password),
        display_name=display_name.strip() or email.split("@")[0],
        role=UserRole(role) if role in ("admin","manager","sales","readonly") else UserRole.SALES,
        is_active=True,
    )
    db.add(user)
    db.commit()
    return RedirectResponse(url="/users", status_code=303)


@router.post("/users/{user_id}/toggle")
def users_toggle(
    user_id: int,
    transfer_to: str = Form(""),
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    user = db.get(User, user_id)
    if user is not None and user.id != admin.id:
        disabling = user.is_active
        user.is_active = not user.is_active
        db.commit()
        if disabling:
            # Bulk-transfer owned records (or back to unassigned pool).
            receiver = None
            if transfer_to.strip().isdigit():
                cand = db.get(User, int(transfer_to))
                if cand is not None and cand.is_active and cand.id != user.id:
                    receiver = cand.id
            from app.routers.ownership import ENTITIES
            moved = 0
            for model, attr in ENTITIES.values():
                moved += (
                    db.query(model)
                    .filter(getattr(model, attr) == user.id)
                    .update({getattr(model, attr): receiver},
                            synchronize_session=False)
                )
            db.commit()
            from app.services.permissions import log_audit
            log_audit(db, admin, "disable_user", "user", user.id,
                      f"moved {moved} records to {receiver}")
    return RedirectResponse(url="/users", status_code=303)


@router.post("/users/{user_id}/role")
def users_role(
    user_id: int,
    role: str = Form(...),
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    user = db.get(User, user_id)
    if user is not None and user.id != admin.id and role in (
        "admin", "manager", "sales", "readonly",
    ):
        old = user.effective_role
        user.role = UserRole(role)
        db.commit()
        from app.services.permissions import log_audit
        log_audit(db, admin, "role_change", "user", user.id, f"{old} -> {role}")
    return RedirectResponse(url="/users", status_code=303)


@router.post("/users/assignment")
def users_assignment(
    mode: str = Form("round_robin"),
    country_map: str = Form(""),
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    import json as _json

    from app.services.app_settings import set_setting
    from app.services.permissions import ASSIGNMENT_MODES
    if mode not in ASSIGNMENT_MODES:
        mode = "round_robin"
    mapping = {}
    for line in country_map.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip() and v.strip().isdigit():
                mapping[k.strip()] = int(v.strip())
    set_setting(db, "assignment_mode", mode)
    set_setting(db, "assignment_country_map", _json.dumps(mapping))
    db.commit()
    return RedirectResponse(url="/users", status_code=303)


@router.post("/users/{user_id}/reset-password")
def users_reset_password(
    request: Request,
    user_id: int,
    password: str = Form(...),
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    """Admin resets another user's password. Never for oneself — the
    admin changes their own password via /account/password."""
    users = db.query(User).order_by(User.id.asc()).all()

    def _render(error: str = "", success: str = "", status: int = 200):
        return templates.TemplateResponse(
            request,
            "users/list.html",
            page_ctx(request, "users", users=users, error=error, success=success),
            status_code=status,
        )

    target = db.get(User, user_id)
    if target is None:
        return _render(error="找不到这个账号", status=404)
    if target.id == admin.id:
        return _render(error="不能重置自己的密码，请用右上角的「修改密码」", status=400)
    if len(password) < 8:
        return _render(error="新密码至少 8 位", status=400)
    if password_too_long(password):
        return _render(error=TOO_LONG_MESSAGE, status=400)
    target.password_hash = hash_password(password)
    db.commit()
    return _render(success=f"已重置 {target.email} 的密码，请把新密码安全地告诉对方。")
