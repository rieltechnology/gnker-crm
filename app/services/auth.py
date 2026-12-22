"""Auth helpers shared by routers: current-user lookup and guards."""

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.services.sessions import parse_session_cookie


def current_user_from_request(request: Request, db: Session) -> User | None:
    user_id = parse_session_cookie(request.cookies.get("gnker_session"))
    if user_id is None:
        return None
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        return None
    return user


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """Dependency for handlers that need a logged-in user."""
    user = current_user_from_request(request, db)
    if user is None:
        raise HTTPException(status_code=401, detail="login required")
    return user


def get_admin_user(current: User = Depends(get_current_user)) -> User:
    if not current.is_admin:
        raise HTTPException(status_code=403, detail="admin required")
    return current


def get_manager_or_admin(current: User = Depends(get_current_user)) -> User:
    if not current.is_manager_or_admin:
        raise HTTPException(status_code=403, detail="manager required")
    return current
