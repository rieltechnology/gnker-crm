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
from app.models import Company, Message, Opportunity, Person, Quote, Sample
from app.rendering import templates
from app.routers.common import page_ctx
from app.services.warmup_mail import is_warmup_message

router = APIRouter(tags=["search"])

GROUP_LIMIT = 10


def _like(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def search_all(db: Session, q: str) -> dict:
    """Grouped search results for a query string. Empty dict groups
    mean "no hits", so the template can render uniformly."""
    q = (q or "").strip()
    groups = {
        "companies": [],
        "people": [],
        "opportunities": [],
        "quotes": [],
        "samples": [],
        "messages": [],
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
            )
        )
        .order_by(Person.name.asc())
        .limit(GROUP_LIMIT)
        .all()
    ):
        company = person.company.name if person.company else ""
        groups["people"].append(
            {
                "label": person.name,
                "detail": " · ".join(x for x in [person.email, company] if x),
                "url": f"/companies/{person.company_id}",
            }
        )

    for opp in (
        db.query(Opportunity)
        .filter(Opportunity.title.ilike(like, escape="\\"))
        .order_by(Opportunity.id.desc())
        .limit(GROUP_LIMIT)
        .all()
    ):
        company = opp.company.name if opp.company else ""
        groups["opportunities"].append(
            {
                "label": opp.title,
                "detail": " · ".join(x for x in [opp.stage.value, company] if x),
                "url": f"/opportunities/{opp.id}",
            }
        )

    for quote in (
        db.query(Quote)
        .filter(Quote.quote_number.ilike(like, escape="\\"))
        .order_by(Quote.id.desc())
        .limit(GROUP_LIMIT)
        .all()
    ):
        groups["quotes"].append(
            {
                "label": quote.quote_number,
                "detail": (
                    f"{quote.currency} {float(quote.amount):,.2f}"
                    if quote.amount is not None
                    else ""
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

    messages = (
        db.query(Message)
        .filter(
            Message.is_deleted == False,  # noqa: E712
            or_(
                Message.subject.ilike(like, escape="\\"),
                Message.sender.ilike(like, escape="\\"),
            ),
        )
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
                "url": f"/mail/{msg.id}",
            }
        )
        if len(groups["messages"]) >= GROUP_LIMIT:
            break

    return groups


@router.get("/search")
def search_page(request: Request, q: str = "", db: Session = Depends(get_db)):
    groups = search_all(db, q)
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
