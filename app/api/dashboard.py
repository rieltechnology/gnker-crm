"""Dashboard statistics API.

Returns the KPI structure the workbench page renders. When the database is
empty (fresh install) every count is 0 and the lists are empty — the page
renders an honest empty state instead of failing. If the database cannot be
reached at all, the endpoint still answers with zeros so the page loads.
"""

from datetime import date, datetime, timedelta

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


def _month_pair(today: date) -> tuple[tuple[int, int], tuple[int, int]]:
    """(this year-month, last year-month) as (year, month) tuples."""
    this_ym = (today.year, today.month)
    if today.month > 1:
        last_ym = (today.year, today.month - 1)
    else:
        last_ym = (today.year - 1, 12)
    return this_ym, last_ym


def _created_counts(db: Session, model, this_ym, last_ym) -> tuple[int, int]:
    """Records created this month / last month (from created_at, real data)."""
    try:
        rows = (
            db.query(
                func.extract("year", model.created_at).label("y"),
                func.extract("month", model.created_at).label("m"),
                func.count(model.id),
            )
            .filter(
                (
                    (func.extract("year", model.created_at) == this_ym[0])
                    & (func.extract("month", model.created_at) == this_ym[1])
                )
                | (
                    (func.extract("year", model.created_at) == last_ym[0])
                    & (func.extract("month", model.created_at) == last_ym[1])
                )
            )
            .group_by("y", "m")
            .all()
        )
    except Exception:
        return 0, 0
    counts = {(int(y), int(m)): n for y, m, n in rows}
    return counts.get(this_ym, 0), counts.get(last_ym, 0)


def _mom(this_n, last_n):
    """Month-over-month change in whole percent, or None with no baseline.

    No baseline (last month = 0) renders as "—" on the page — never invented.
    """
    if not last_n:
        return None
    return round((this_n - last_n) / last_n * 100)


def _open_amounts(db: Session, ym=None) -> dict[str, float]:
    """Open-opportunity amounts summed per currency.

    ym is None for the all-time total, or a (year, month) pair to restrict
    to opportunities created in that month.
    """
    try:
        query = db.query(
            Opportunity.currency,
            func.coalesce(func.sum(Opportunity.amount), 0),
        ).filter(Opportunity.stage.in_(OPEN_STAGES))
        if ym is not None:
            query = query.filter(
                func.extract("year", Opportunity.created_at) == ym[0],
                func.extract("month", Opportunity.created_at) == ym[1],
            )
        rows = query.group_by(Opportunity.currency).all()
    except Exception:
        return {}
    return {cur: float(total) for cur, total in rows if float(total) > 0}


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

    # Stale opportunities (7+ days without an update, still open) — the
    # number the "7天未更新商机跟进提醒" workflow watches. Shown as its
    # own KPI card on the workbench.
    stale_opportunities = 0
    try:
        cutoff = datetime.utcnow() - timedelta(days=7)
        stale_opportunities = (
            db.query(func.count(Opportunity.id))
            .filter(Opportunity.updated_at < cutoff)
            .filter(
                Opportunity.stage.notin_(
                    [OpportunityStage.WON, OpportunityStage.LOST]
                )
            )
            .scalar()
            or 0
        )
    except Exception:
        stale_opportunities = 0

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

    # Month-over-month (from created_at) and the open-pipeline amount.
    # All numbers are real; a missing baseline yields None -> "—" on the page.
    this_ym, last_ym = _month_pair(date.today())
    mom = {
        "companies": _mom(*_created_counts(db, Company, this_ym, last_ym)),
        "opportunities": _mom(*_created_counts(db, Opportunity, this_ym, last_ym)),
        "quotes": _mom(*_created_counts(db, Quote, this_ym, last_ym)),
        "samples": _mom(*_created_counts(db, Sample, this_ym, last_ym)),
        "tasks": _mom(*_created_counts(db, Task, this_ym, last_ym)),
    }
    open_amount = None
    try:
        totals = _open_amounts(db)
        if totals:
            # Hero metric uses the currency with the largest open total;
            # other currencies are listed, not converted or hidden.
            dominant = max(totals, key=lambda cur: totals[cur])
            other = {cur: val for cur, val in totals.items() if cur != dominant}
            this_month_amounts = _open_amounts(db, this_ym)
            last_month_amounts = _open_amounts(db, last_ym)
            mom["open_amount"] = _mom(
                this_month_amounts.get(dominant, 0.0),
                last_month_amounts.get(dominant, 0.0),
            )
            open_amount = {
                "currency": dominant,
                "value": totals[dominant],
                "other": other,
            }
        else:
            mom["open_amount"] = None
    except Exception:
        open_amount = None
        mom["open_amount"] = None

    return {
        "kpis": {
            "companies": companies,
            "opportunities": open_opportunities,
            "quotes": quotes,
            "samples": samples,
            "documents": documents,
            "tasks_open": open_tasks,
            "stale_opportunities": stale_opportunities,
            "sourcing_total": sourcing_total,
            "sourcing_pending": sourcing_pending,
            "open_amount": open_amount,
            "mom": mom,
        },
        "pipeline_by_stage": by_stage,
        "funnel": funnel,
        "monthly_new_opportunities": monthly,
        "links_by_status": links_by_status,
        "recent_opportunities": recent,
        "upcoming_tasks": upcoming_tasks,
        "expiring_quotes": expiring_quotes,
    }
