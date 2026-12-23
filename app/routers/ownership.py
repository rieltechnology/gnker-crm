"""Ownership claim / reassign + audit log page （客户带不走）."""

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import (
    AuditLog,
    Company,
    MessengerConversation,
    Opportunity,
    Person,
    QuoteRequest,
    Task,
    User,
    WebChatConversation,
    WhatsappConversation,
)
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query
from app.services.auth import get_admin_user, get_current_user
from app.services.permissions import log_audit

router = APIRouter(tags=["ownership"])

ENTITIES = {
    "company": (Company, "owner_user_id"),
    "person": (Person, "owner_user_id"),
    "opportunity": (Opportunity, "owner_user_id"),
    "task": (Task, "owner_user_id"),
    "quote-request": (QuoteRequest, "owner_user_id"),
    "whatsapp": (WhatsappConversation, "assigned_user_id"),
    "messenger": (MessengerConversation, "assigned_user_id"),
    "web-chat": (WebChatConversation, "assigned_user_id"),
}


def _load(db, entity, entity_id):
    if entity not in ENTITIES:
        raise HTTPException(status_code=404, detail="unknown entity")
    model, attr = ENTITIES[entity]
    obj = db.get(model, entity_id)
    if obj is None:
        raise HTTPException(status_code=404, detail="not found")
    return obj, attr


@router.post("/ownership/{entity}/{entity_id}/claim")
def claim(
    entity: str,
    entity_id: int,
    request: Request,
    next: str = Form("/today"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Sales claims an unassigned-pool record; becomes theirs only.

    Atomic: a single UPDATE ... WHERE owner IS NULL decides the
    winner, so two simultaneous claims cannot both succeed (the
    loser's rowcount is 0 -> 409)."""
    _load(db, entity, entity_id)  # 404 for unknown entity/record
    model, attr = ENTITIES[entity]
    column = getattr(model, attr)
    updated = (
        db.query(model)
        .filter(model.id == entity_id, column.is_(None))
        .update({column: user.id}, synchronize_session=False)
    )
    if not updated:
        db.rollback()
        raise HTTPException(status_code=409, detail="already owned")
    db.commit()
    db.expire_all()
    log_audit(db, user, "claim", entity, entity_id)
    target = next if next.startswith("/") and not next.startswith("//") else "/today"
    return RedirectResponse(url=target, status_code=303)


@router.post("/ownership/{entity}/{entity_id}/reassign")
def reassign(
    entity: str,
    entity_id: int,
    user_id: int = Form(...),
    next: str = Form("/today"),
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    if not actor.is_manager_or_admin:
        raise HTTPException(status_code=403, detail="manager required")
    obj, attr = _load(db, entity, entity_id)
    target_user = db.get(User, user_id)
    if target_user is None or not target_user.is_active:
        raise HTTPException(status_code=400, detail="target user inactive")
    old = getattr(obj, attr)
    setattr(obj, attr, user_id)
    db.commit()
    log_audit(db, actor, "reassign", entity, entity_id, f"{old} -> {user_id}")
    target = next if next.startswith("/") and not next.startswith("//") else "/today"
    return RedirectResponse(url=target, status_code=303)


@router.get("/settings/audit-log")
def audit_log_page(
    request: Request,
    action: str = "",
    actor: str = "",
    page: int = 1,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    query = db.query(AuditLog).order_by(AuditLog.id.desc())
    if action:
        query = query.filter(AuditLog.action == action)
    if actor:
        query = query.filter(AuditLog.actor_email.ilike(f"%{actor}%"))
    pagination = paginate_query(query, request)
    rows = pagination.items
    actions = [
        r[0]
        for r in db.query(AuditLog.action).distinct().order_by(AuditLog.action)
    ]
    return templates.TemplateResponse(
        request,
        "settings/audit_log.html",
        page_ctx(
            request, "audit_log", rows=rows, pagination=pagination,
            action=action, actor=actor, actions=actions,
        ),
    )
