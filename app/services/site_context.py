"""Current-site context (S1 multi-site foundation).

One workbench, multiple B2B sites. The middleware resolves the current
site per request (cookie ``gnker_site``; ``all`` = admin-only all-sites
view) and stores it in a contextvar. A SQLAlchemy ``do_orm_execute``
listener then adds ``site_id = current`` loader criteria to every SELECT
touching a site-scoped model, so lists/search/today/consoles are
filtered server-side without touching each query. With a single site
(GNKER, id 1) and all rows backfilled to it, behaviour is unchanged.

No context (worker, public webhooks, direct service calls) = no
filtering; inbound channel code stamps site_id from its account/token.
New rows created inside a request are stamped with the current site by
a ``before_flush`` listener when they still carry the default.
"""

import contextvars

from sqlalchemy import event
from sqlalchemy.orm import Session, with_loader_criteria

from app.models.site import DEFAULT_SITE_ID, Site, UserSite

COOKIE_NAME = "gnker_site"
ALL_SITES = "all"

_current_site: contextvars.ContextVar = contextvars.ContextVar(
    "gnker_current_site", default=None
)

SCOPED_MODELS = []


def _load_scoped():
    if SCOPED_MODELS:
        return SCOPED_MODELS
    from app import models as m

    names = [
        "Company", "Person", "Opportunity", "Quote", "ProformaInvoice",
        "SalesContract", "Sample", "Product", "ProductAsset", "Message",
        "MailAccount", "WhatsappAccount", "WhatsappConversation",
        "WhatsappBroadcast", "MessengerAccount", "MessengerConversation",
        "WebChatConversation", "QuoteRequest", "PriceTier", "ExactModel",
        "AcquisitionCandidate", "AcquisitionLead", "OutreachTemplate",
        "OutreachSequence", "OutreachSend", "Task", "Note", "Document",
        "ExternalLinkPlatform", "Workflow", "CustomerTag", "ApiToken",
        "Notification", "SavedView", "ReplyTemplate", "InternalConversation",
    ]
    SCOPED_MODELS.extend(getattr(m, n) for n in names)
    return SCOPED_MODELS


def set_current_site(site_id):
    """site_id int, or None for all-sites / no filtering."""
    return _current_site.set(site_id)


def reset_current_site(token):
    _current_site.reset(token)


def current_site_id():
    return _current_site.get()


@event.listens_for(Session, "do_orm_execute")
def _site_filter(execute_state):
    site_id = _current_site.get()
    if site_id is None or not execute_state.is_select:
        return
    if execute_state.execution_options.get("skip_site_filter"):
        return
    for model in _load_scoped():
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(
                model, model.site_id == site_id, include_aliases=True
            )
        )


@event.listens_for(Session, "before_flush")
def _stamp_site(session, flush_context, instances):
    site_id = _current_site.get()
    if site_id is None or site_id == DEFAULT_SITE_ID:
        return
    scoped = tuple(_load_scoped())
    for obj in session.new:
        if isinstance(obj, scoped) and getattr(obj, "site_id", None) in (
            None, DEFAULT_SITE_ID,
        ):
            obj.site_id = site_id


def ensure_default_site(db):
    site = db.get(Site, DEFAULT_SITE_ID)
    if site is None:
        site = Site(id=DEFAULT_SITE_ID, name="GNKER", brand_name="GNKER",
                    domain="www.gnker.com", business_type="B2B")
        db.add(site)
        db.commit()
    return site


def accessible_sites(db, user):
    """Sites the user may view. Admin (boss) sees all; members only
    their user_sites rows (existing users were granted GNKER)."""
    ensure_default_site(db)
    if user is None:
        return []
    if getattr(user, "is_admin", False):
        return db.query(Site).order_by(Site.id).all()
    rows = (
        db.query(Site)
        .join(UserSite, UserSite.site_id == Site.id)
        .filter(UserSite.user_id == user.id)
        .order_by(Site.id)
        .all()
    )
    return rows or [db.get(Site, DEFAULT_SITE_ID)]


def resolve_current(db, user, cookie_value):
    """Return (current_site_id or None for all, accessible sites)."""
    sites = accessible_sites(db, user)
    ids = [s.id for s in sites]
    if cookie_value == ALL_SITES and getattr(user, "is_admin", False):
        return None, sites
    try:
        wanted = int(cookie_value)
    except (TypeError, ValueError):
        wanted = None
    if wanted in ids:
        return wanted, sites
    return (ids[0] if ids else DEFAULT_SITE_ID), sites


def site_visible(obj) -> bool:
    """Detail-page guard for db.get() loads (loader criteria do not
    apply to identity-map gets)."""
    site_id = _current_site.get()
    if site_id is None or obj is None:
        return True
    return getattr(obj, "site_id", DEFAULT_SITE_ID) == site_id
