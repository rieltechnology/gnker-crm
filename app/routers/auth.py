"""Login, first-time setup, logout and user management.

The first admin is created on /setup, which stops working the moment any
user exists. Sessions are HMAC-signed cookies (see
app/services/sessions.py); there is no server-side session store.
"""

import re

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User, UserRole
from app.rendering import templates
from app.routers.common import page_ctx
from app.services.auth import get_admin_user, get_current_user
from app.services.passwords import hash_password, verify_password
from app.services.sessions import COOKIE_NAME, MAX_AGE, make_session_cookie

router = APIRouter(tags=["auth"])

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _set_session(resp: RedirectResponse, user: User) -> RedirectResponse:
    resp.set_cookie(
        COOKIE_NAME,
        make_session_cookie(user.id),
        max_age=MAX_AGE,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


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
    return _set_session(RedirectResponse(url="/dashboard", status_code=303), user)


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
    user = db.query(User).filter(User.email == email).first()
    if user is None or not user.is_active or not verify_password(password, user.password_hash):
        return templates.TemplateResponse(
            request,
            "auth/login.html",
            page_ctx(request, "login", error="邮箱或密码不对，或者账号已被停用"),
            status_code=401,
        )
    target = next if next.startswith("/") and not next.startswith("//") else "/dashboard"
    return _set_session(RedirectResponse(url=target, status_code=303), user)


@router.get("/logout")
def logout():
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME, path="/")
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
    return templates.TemplateResponse(
        request,
        "users/list.html",
        page_ctx(request, "users", users=users, error="", success=""),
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
        role=UserRole.ADMIN if role == "admin" else UserRole.MEMBER,
        is_active=True,
    )
    db.add(user)
    db.commit()
    return RedirectResponse(url="/users", status_code=303)


@router.post("/users/{user_id}/toggle")
def users_toggle(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    user = db.get(User, user_id)
    if user is not None and user.id != admin.id:
        user.is_active = not user.is_active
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
    target.password_hash = hash_password(password)
    db.commit()
    return _render(success=f"已重置 {target.email} 的密码，请把新密码安全地告诉对方。")
