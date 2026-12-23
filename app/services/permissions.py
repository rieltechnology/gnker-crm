"""Employee roles, ownership filtering, audit, auto-assignment.

客户带不走： sales/readonly users only ever see records they own plus the
unassigned pool. Filtering is server-side via SQLAlchemy loader criteria
(same mechanism as the S1 site filter), so lists/search/today/consoles/
badges are all covered without touching each query. Admin/manager see
everything in the site. No context (worker/webhooks) = no filtering;
inbound code auto-assigns new conversations to active sales staff so the
company WhatsApp/Messenger number stays in the workbench.
"""

import contextvars
import json

from sqlalchemy import event, or_
from sqlalchemy.orm import Session, with_loader_criteria

from app.models.audit import AuditLog

_current_user: contextvars.ContextVar = contextvars.ContextVar(
    "gnker_current_user", default=None
)

# (model name, owner attribute) pairs filtered for sales/readonly.
OWNED = [
    ("Company", "owner_user_id"),
    ("Person", "owner_user_id"),
    ("Opportunity", "owner_user_id"),
    ("Task", "owner_user_id"),
    ("QuoteRequest", "owner_user_id"),
    ("Quote", "owner_user_id"),
    ("Sample", "owner_user_id"),
    ("ProformaInvoice", "owner_user_id"),
    ("SalesContract", "owner_user_id"),
    ("WhatsappConversation", "assigned_user_id"),
    ("MessengerConversation", "assigned_user_id"),
    ("WebChatConversation", "assigned_user_id"),
]

_MODELS = []


def _load_models():
    if _MODELS:
        return _MODELS
    from app import models as m

    _MODELS.extend((getattr(m, name), attr) for name, attr in OWNED)
    return _MODELS


def set_current_user(user):
    """Store (id, effective_role) for the request; returns token."""
    value = None
    if user is not None:
        value = (user.id, getattr(user, "effective_role", "manager"))
    return _current_user.set(value)


def reset_current_user(token):
    _current_user.reset(token)


def current_user_ctx():
    return _current_user.get()


@event.listens_for(Session, "do_orm_execute")
def _ownership_filter(execute_state):
    ctx = _current_user.get()
    if ctx is None or not execute_state.is_select:
        return
    user_id, role = ctx
    if role not in ("sales", "readonly"):
        return
    if execute_state.execution_options.get("skip_ownership_filter"):
        return
    for model, attr in _load_models():
        col = getattr(model, attr)
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(
                model,
                or_(col == user_id, col.is_(None)),
                include_aliases=True,
            )
        )


def owner_visible(obj, user) -> bool:
    """Detail-page guard (loader criteria do not apply to db.get)."""
    if obj is None or user is None:
        return obj is not None
    if not getattr(user, "sees_own_only", False):
        return True
    owner = getattr(obj, "owner_user_id", None)
    if owner is None:
        owner = getattr(obj, "assigned_user_id", None)
    return owner is None or owner == user.id


def log_audit(db, actor, action, entity="", entity_id=None, detail="", ip=""):
    """Append an audit row; never raises into the caller's flow."""
    try:
        db.add(
            AuditLog(
                actor_user_id=getattr(actor, "id", None),
                actor_email=getattr(actor, "email", "") or "",
                action=action,
                entity=entity,
                entity_id=entity_id,
                detail=str(detail)[:2000],
                ip=ip or "",
            )
        )
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


# ---- Auto-assignment of inbound conversations/requests ----

ASSIGNMENT_MODES = ("off", "round_robin", "by_country")


def assignment_mode(db) -> str:
    from app.services.app_settings import get_setting

    mode = (get_setting(db, "assignment_mode") or "").strip()
    return mode if mode in ASSIGNMENT_MODES else "round_robin"


def _active_sales(db):
    from app.models import User

    users = (
        db.query(User)
        .filter(User.is_active == True)  # noqa: E712
        .order_by(User.id)
        .all()
    )
    return [u for u in users if u.effective_role == "sales"]


def pick_assignee(db, country: str = ""):
    """Next sales user id for a new inbound record, or None.

    Default round-robin when sales staff exist; by_country uses the
    settings map {"Germany": user_id, ...} and falls back to round-robin.
    Mode off (or no sales staff) leaves the record in the unassigned pool.
    """
    from app.services.app_settings import get_setting, set_setting

    mode = assignment_mode(db)
    if mode == "off":
        return None
    sales = _active_sales(db)
    if not sales:
        return None
    if mode == "by_country" and country:
        try:
            mapping = json.loads(get_setting(db, "assignment_country_map") or "{}")
        except Exception:
            mapping = {}
        wanted = mapping.get(country) or mapping.get(country.strip().title())
        if wanted and any(u.id == int(wanted) for u in sales):
            return int(wanted)
    try:
        cursor = int(get_setting(db, "assignment_rr_cursor") or "0")
    except ValueError:
        cursor = 0
    chosen = sales[cursor % len(sales)]
    set_setting(db, "assignment_rr_cursor", str(cursor + 1))
    db.commit()
    return chosen.id


def auto_assign(db, obj, attr="assigned_user_id", country=""):
    """Assign obj if unassigned; returns assignee id or None."""
    if getattr(obj, attr, None):
        return getattr(obj, attr)
    assignee = pick_assignee(db, country)
    if assignee:
        setattr(obj, attr, assignee)
    return assignee
