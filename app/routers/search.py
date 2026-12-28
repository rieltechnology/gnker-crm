"""Global search — one box for companies, people, deals, quotes,
samples, and mail.

Substring match (case-insensitive) across the fields a salesperson
actually remembers: a company name, a contact's email, a quote
number, a mail subject. Warmup mail is excluded so seed traffic
never drowns real results. Each group is capped; the page links
straight to the record.
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import (Company, Message, MessengerConversation,
                        MessengerMessage, Opportunity, Person, Product,
                        Quote, Sample, Task, WebChatConversation,
                        WebChatMessage, WhatsappConversation, WhatsappMessage)
from app.rendering import templates
from app.routers.common import page_ctx
from app.services.auth import get_current_user
from app.services.permissions import current_user_ctx
from app.services.warmup_mail import is_warmup_message

router = APIRouter(tags=["search"])

GROUP_LIMIT = 10


def _like(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _viewer(db: Session, user):
    """(user_id, sees_own_only) from the explicit user or the
    request ownership context. Quote/Sample/etc. are already
    ownership-filtered by loader criteria; mail and cross-record
    name matches need the explicit check below."""
    if user is not None:
        return user.id, bool(getattr(user, "sees_own_only", False))
    ctx = current_user_ctx()
    if ctx is not None:
        return ctx[0], ctx[1] in ("sales", "readonly")
    return None, False


def _visible_name(obj, user_id, own_only) -> str:
    if obj is None:
        return ""
    if own_only:
        owner = getattr(obj, "owner_user_id", None)
        if owner is not None and owner != user_id:
            return ""
    return obj.name or ""


def search_all(db: Session, q: str, user=None) -> dict:
    """Grouped search results for a query string. Empty dict groups
    mean "no hits", so the template can render uniformly."""
    user_id, own_only = _viewer(db, user)
    q = (q or "").strip()
    groups = {
        "companies": [],
        "people": [],
        "opportunities": [],
        "quotes": [],
        "samples": [],
        "messages": [],
        "whatsapp": [],
        "messenger": [],
        "web_chat": [],
        "products": [],
        "tasks": [],
    }
    if len(q) < 2:
        return groups
    like = _like(q)

    for company in (
        db.query(Company)
        .filter(
            or_(
                Company.name.ilike(like, escape="\\"),
                Company.website.ilike(like, escape="\\"),
            )
        )
        .order_by(Company.name.asc())
        .limit(GROUP_LIMIT)
        .all()
    ):
        groups["companies"].append(
            {
                "label": company.name,
                "detail": company.website or company.country or "",
                "url": f"/companies/{company.id}",
            }
        )

    for person in (
        db.query(Person)
        .filter(
            or_(
                Person.name.ilike(like, escape="\\"),
                Person.email.ilike(like, escape="\\"),
                Person.phone.ilike(like, escape="\\"),
            )
        )
        .order_by(Person.name.asc())
        .limit(GROUP_LIMIT)
        .all()
    ):
        company = _visible_name(person.company, user_id, own_only)
        groups["people"].append(
            {
                "label": person.name,
                "detail": " · ".join(
                    x for x in [person.email, person.phone, company] if x
                ),
                "url": f"/companies/{person.company_id}",
            }
        )

    company_match_ids = db.query(Company.id).filter(
        Company.name.ilike(like, escape="\\")
    )
    for opp in (
        db.query(Opportunity)
        .filter(
            or_(
                Opportunity.title.ilike(like, escape="\\"),
                Opportunity.company_id.in_(company_match_ids),
            )
        )
        .order_by(Opportunity.id.desc())
        .limit(GROUP_LIMIT)
        .all()
    ):
        company = _visible_name(opp.company, user_id, own_only)
        groups["opportunities"].append(
            {
                "label": opp.title,
                "detail": " · ".join(x for x in [opp.stage.value, company] if x),
                "url": f"/opportunities/{opp.id}",
            }
        )

    person_match_ids = db.query(Person.id).filter(
        Person.name.ilike(like, escape="\\")
    )
    opp_match_ids = db.query(Opportunity.id).filter(
        or_(
            Opportunity.company_id.in_(company_match_ids),
            Opportunity.person_id.in_(person_match_ids),
        )
    )
    for quote in (
        db.query(Quote)
        .filter(
            or_(
                Quote.quote_number.ilike(like, escape="\\"),
                Quote.opportunity_id.in_(opp_match_ids),
            )
        )
        .order_by(Quote.id.desc())
        .limit(GROUP_LIMIT)
        .all()
    ):
        customer = ""
        if quote.opportunity is not None:
            customer = _visible_name(
                quote.opportunity.company, user_id, own_only
            ) or _visible_name(
                quote.opportunity.person, user_id, own_only
            )
        groups["quotes"].append(
            {
                "label": quote.quote_number,
                "detail": " · ".join(
                    x
                    for x in [
                        customer,
                        f"{quote.currency} {float(quote.amount):,.2f}"
                        if quote.amount is not None
                        else "",
                    ]
                    if x
                ),
                "url": f"/quotes/{quote.id}",
            }
        )

    for sample in (
        db.query(Sample)
        .filter(
            or_(
                Sample.product_name.ilike(like, escape="\\"),
                Sample.tracking_number.ilike(like, escape="\\"),
            )
        )
        .order_by(Sample.id.desc())
        .limit(GROUP_LIMIT)
        .all()
    ):
        groups["samples"].append(
            {
                "label": sample.product_name or f"样品 #{sample.id}",
                "detail": sample.tracking_number or "",
                "url": f"/samples/{sample.id}",
            }
        )

    mail_query = db.query(Message).filter(
        Message.is_deleted == False,  # noqa: E712
        or_(
            Message.subject.ilike(like, escape="\\"),
            Message.sender.ilike(like, escape="\\"),
            Message.body_text.ilike(like, escape="\\"),
        ),
    )
    if own_only:
        # Sales only see mail linked to a visible company/person,
        # or mail with no CRM link at all (shared pool). Company /
        # Person subqueries run under the ownership loader criteria.
        from sqlalchemy import and_

        mail_query = mail_query.filter(
            or_(
                and_(
                    Message.company_id.is_(None),
                    Message.person_id.is_(None),
                ),
                Message.company_id.in_(db.query(Company.id)),
                Message.person_id.in_(db.query(Person.id)),
            )
        )
    messages = (
        mail_query
        .order_by(Message.id.desc())
        .limit(GROUP_LIMIT * 3)
        .all()
    )
    for msg in messages:
        if is_warmup_message(msg):
            continue
        groups["messages"].append(
            {
                "label": msg.subject or "(无主题)",
                "detail": msg.sender,
                "snippet": _snippet(msg.body_text, q),
                "url": f"/mail/{msg.id}",
            }
        )
        if len(groups["messages"]) >= GROUP_LIMIT:
            break

    _chat_groups(db, q, like, groups)
    return groups


def _snippet(text, q, width=90):
    text = " ".join((text or "").split())
    if not text:
        return ""
    idx = text.lower().find(q.lower())
    if idx < 0:
        return text[:width]
    start = max(0, idx - 30)
    return ("…" if start else "") + text[start:start + width] + "…"


def _chat_groups(db, q, like, groups):
    """WhatsApp/Messenger/web-chat message hits. Conversation queries
    run under ownership+site filters; messages join through visible
    conversations only, so sales never see others' chats."""
    wa_convs = {(c.account_id, c.wa_id): c for c in db.query(WhatsappConversation).all()}
    for msg in (db.query(WhatsappMessage)
                .filter(WhatsappMessage.body_text.ilike(like, escape="\\"))
                .order_by(WhatsappMessage.id.desc()).limit(60).all()):
        conv = wa_convs.get((msg.account_id, msg.wa_id))
        if conv is None:
            continue
        groups["whatsapp"].append({
            "label": msg.customer_name or msg.wa_id,
            "detail": "WhatsApp", "snippet": _snippet(msg.body_text, q),
            "url": f"/whatsapp/{msg.account_id}/{msg.wa_id}"})
        if len(groups["whatsapp"]) >= GROUP_LIMIT:
            break
    ms_convs = {c.id: c for c in db.query(MessengerConversation).all()}
    for msg in (db.query(MessengerMessage)
                .filter(MessengerMessage.body_text.ilike(like, escape="\\"))
                .order_by(MessengerMessage.id.desc()).limit(60).all()):
        conv = ms_convs.get(msg.conversation_id)
        if conv is None:
            continue
        groups["messenger"].append({
            "label": conv.customer_name or conv.psid,
            "detail": "Messenger", "snippet": _snippet(msg.body_text, q),
            "url": f"/messenger/{conv.account_id}/{conv.psid}"})
        if len(groups["messenger"]) >= GROUP_LIMIT:
            break
    wc_convs = {c.id: c for c in db.query(WebChatConversation).all()}
    for msg in (db.query(WebChatMessage)
                .filter(WebChatMessage.body.ilike(like, escape="\\"))
                .order_by(WebChatMessage.id.desc()).limit(60).all()):
        conv = wc_convs.get(msg.conversation_id)
        if conv is None:
            continue
        groups["web_chat"].append({
            "label": conv.visitor_email or "网站访客",
            "detail": conv.visitor_country or "网站聊天",
            "snippet": _snippet(msg.body, q),
            "url": f"/web-chat/{conv.id}"})
        if len(groups["web_chat"]) >= GROUP_LIMIT:
            break
    for product in (db.query(Product).filter(or_(
            Product.name.ilike(like, escape="\\"),
            Product.sku.ilike(like, escape="\\"),
            Product.spec.ilike(like, escape="\\")))
            .order_by(Product.name).limit(GROUP_LIMIT).all()):
        groups["products"].append({
            "label": product.name, "detail": product.sku,
            "snippet": _snippet(product.spec, q),
            "url": f"/products/{product.id}/edit"})
    for task in (db.query(Task).filter(Task.title.ilike(like, escape="\\"))
                 .order_by(Task.id.desc()).limit(GROUP_LIMIT).all()):
        groups["tasks"].append({
            "label": task.title,
            "detail": str(task.due_date or ""), "url": "/tasks"})


@router.get("/search")
def search_page(request: Request, q: str = "", db: Session = Depends(get_db),
                user=Depends(get_current_user)):
    groups = search_all(db, q, user)
    total = sum(len(items) for items in groups.values())
    return templates.TemplateResponse(
        request,
        "search/results.html",
        page_ctx(
            request,
            "search",
            q=q.strip(),
            groups=groups,
            total=total,
        ),
    )


GROUP_LABELS = {
    "companies": "公司", "people": "联系人", "opportunities": "商机",
    "quotes": "报价", "samples": "样品", "messages": "邮件",
    "whatsapp": "WhatsApp", "messenger": "Messenger",
    "web_chat": "网站聊天", "products": "产品", "tasks": "任务",
}


@router.get("/api/search")
def search_api(q: str = "", db: Session = Depends(get_db),
               user=Depends(get_current_user)):
    """Ctrl+K palette feed: grouped, permission-filtered (loader
    criteria), snippet included for highlight."""
    groups = search_all(db, q, user)
    return {
        "q": q.strip(),
        "groups": [
            {"key": k, "label": GROUP_LABELS[k], "items": v}
            for k, v in groups.items() if v
        ],
        "total": sum(len(v) for v in groups.values()),
    }


@router.get("/api/typeahead")
def typeahead_api(kind: str = "", q: str = "",
                  db: Session = Depends(get_db),
                  user=Depends(get_current_user)):
    """表单 typeahead（第5批）：公司/联系人/产品搜索下拉。

    与全局搜索同权限口径（ownership loader criteria 自动过滤，
    联系人的公司名走 _visible_name 脱敏）；单字可查（中文名），
    上限 10 条，返回 id/label/detail 供 JS 写回原 select。
    """
    user_id, own_only = _viewer(db, user)
    q = (q or "").strip()
    if kind not in ("company", "person", "product") or not q:
        return {"kind": kind, "q": q, "items": []}
    like = _like(q)
    items = []
    if kind == "company":
        rows = (
            db.query(Company)
            .filter(or_(Company.name.ilike(like, escape="\\"),
                        Company.website.ilike(like, escape="\\"),
                        Company.country.ilike(like, escape="\\")))
            .order_by(Company.name.asc()).limit(GROUP_LIMIT).all()
        )
        items = [{"id": c.id, "label": c.name,
                  "detail": c.country or c.website or ""} for c in rows]
    elif kind == "person":
        rows = (
            db.query(Person)
            .filter(or_(Person.name.ilike(like, escape="\\"),
                        Person.email.ilike(like, escape="\\"),
                        Person.phone.ilike(like, escape="\\")))
            .order_by(Person.name.asc()).limit(GROUP_LIMIT).all()
        )
        items = [{"id": p.id, "label": p.name,
                  "detail": " · ".join(x for x in [
                      p.email, _visible_name(p.company, user_id, own_only)]
                      if x)} for p in rows]
    else:
        rows = (
            db.query(Product)
            .filter(or_(Product.name.ilike(like, escape="\\"),
                        Product.sku.ilike(like, escape="\\")))
            .order_by(Product.name.asc()).limit(GROUP_LIMIT).all()
        )
        items = [{"id": p.id, "label": p.name,
                  "detail": p.sku or ""} for p in rows]
    return {"kind": kind, "q": q, "items": items}
