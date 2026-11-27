"""Dashboard statistics API.

Returns the KPI structure the workbench page renders. When the database is
empty (fresh install) every count is 0 and the lists are empty — the page
renders an honest empty state instead of failing. If the database cannot be
reached at all, the endpoint still answers with zeros so the page loads.
"""

from datetime import date, timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import (
    Company,
    Document,
    ExternalLinkPlatform,
    Opportunity,
    Quote,
    Sample,
    SourcingItem,
    Task,
)
from app.models.opportunity import OpportunityStage
from app.models.sourcing import SourcingStatus
from app.models.task import TaskStatus

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

OPEN_STAGES = [
    s
    for s in OpportunityStage
    if s not in (OpportunityStage.WON, OpportunityStage.LOST)
]


def _count(db: Session, model) -> int:
    try:
        return db.query(func.count(model.id)).scalar() or 0
    except Exception:
        return 0


@router.get("/summary")
def summary(db: Session = Depends(get_db)):
    companies = _count(db, Company)
    quotes = _count(db, Quote)
    samples = _count(db, Sample)
    documents = _count(db, Document)
    sourcing_total = _count(db, SourcingItem)

    open_opportunities = 0
    by_stage = {}
    monthly = {}
    try:
        rows = (
            db.query(Opportunity.stage, func.count(Opportunity.id))
            .group_by(Opportunity.stage)
            .all()
        )
        by_stage = {stage.value: n for stage, n in rows}
        open_opportunities = sum(
            n for stage, n in rows if stage in OPEN_STAGES
        )
    except Exception:
        by_stage = {}

    # New opportunities per month, last 12 months (real counts from created_at).
    try:
        today = date.today()
        labels = []
        for i in range(11, -1, -1):
            year = today.year
            month = today.month - i
            while month <= 0:
                month += 12
                year -= 1
            labels.append((year, month))
        counts = {(y, m): 0 for y, m in labels}
        rows = (
            db.query(
                func.extract("year", Opportunity.created_at).label("y"),
                func.extract("month", Opportunity.created_at).label("m"),
                func.count(Opportunity.id),
            )
            .group_by("y", "m")
            .all()
        )
        for y, m, n in rows:
            if (int(y), int(m)) in counts:
                counts[(int(y), int(m))] = n
        month_names = [
            "Jan", "Feb", "Mar", "Apr", "May", "Jun",
            "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
        ]
        monthly = {
            "labels": [f"{month_names[m - 1]} {y}" for y, m in labels],
            "values": [counts[(y, m)] for y, m in labels],
        }
    except Exception:
        monthly = {"labels": [], "values": []}

    links_by_status = {}
    try:
        rows = (
            db.query(ExternalLinkPlatform.status, func.count(ExternalLinkPlatform.id))
            .group_by(ExternalLinkPlatform.status)
            .all()
        )
        links_by_status = {status.value: n for status, n in rows}
    except Exception:
        links_by_status = {}

    sourcing_pending = 0
    try:
        sourcing_pending = (
            db.query(func.count(SourcingItem.id))
            .filter(SourcingItem.status == SourcingStatus.PENDING)
            .scalar()
            or 0
        )
    except Exception:
        sourcing_pending = 0

    open_tasks = 0
    try:
        open_tasks = (
            db.query(func.count(Task.id))
            .filter(Task.status == TaskStatus.OPEN)
            .scalar()
            or 0
        )
    except Exception:
        open_tasks = 0

    funnel = []
    try:
        for stage in OpportunityStage:
            stage_opps = (
                db.query(Opportunity).filter(Opportunity.stage == stage).all()
            )
            amounts: dict[str, float] = {}
            for opp in stage_opps:
                if opp.amount is not None:
                    amounts[opp.currency] = (
                        amounts.get(opp.currency, 0.0) + float(opp.amount)
                    )
            funnel.append(
                {"stage": stage.value, "count": len(stage_opps), "amounts": amounts}
            )
    except Exception:
        funnel = []

    recent = []
    try:
        for opp in (
            db.query(Opportunity).order_by(Opportunity.id.desc()).limit(8).all()
        ):
            recent.append(
                {
                    "id": opp.id,
                    "title": opp.title,
                    "stage": opp.stage.value,
                    "amount": float(opp.amount) if opp.amount is not None else None,
                    "currency": opp.currency,
                }
            )
    except Exception:
        recent = []

    upcoming_tasks = []
    try:
        for task in (
            db.query(Task)
            .filter(Task.status == TaskStatus.OPEN)
            .order_by(Task.due_date.asc().nulls_last(), Task.id.desc())
            .limit(8)
            .all()
        ):
            upcoming_tasks.append(
                {
                    "id": task.id,
                    "title": task.title,
                    "due_date": task.due_date.isoformat() if task.due_date else None,
                    "overdue": bool(
                        task.due_date is not None and task.due_date < date.today()
                    ),
                }
            )
    except Exception:
        upcoming_tasks = []

    expiring_quotes = []
    try:
        horizon = date.today() + timedelta(days=7)
        for quote in (
            db.query(Quote)
            .filter(Quote.valid_until.isnot(None))
            .filter(Quote.valid_until <= horizon)
            .order_by(Quote.valid_until.asc())
            .limit(8)
            .all()
        ):
            expiring_quotes.append(
                {
                    "id": quote.id,
                    "quote_number": quote.quote_number,
                    "valid_until": quote.valid_until.isoformat(),
                    "days_left": (quote.valid_until - date.today()).days,
                }
            )
    except Exception:
        expiring_quotes = []

    return {
        "kpis": {
            "companies": companies,
            "opportunities": open_opportunities,
            "quotes": quotes,
            "samples": samples,
            "documents": documents,
            "tasks_open": open_tasks,
            "sourcing_total": sourcing_total,
            "sourcing_pending": sourcing_pending,
        },
        "pipeline_by_stage": by_stage,
        "funnel": funnel,
        "monthly_new_opportunities": monthly,
        "links_by_status": links_by_status,
        "recent_opportunities": recent,
        "upcoming_tasks": upcoming_tasks,
        "expiring_quotes": expiring_quotes,
    }
