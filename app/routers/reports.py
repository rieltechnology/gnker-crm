"""Sales reports — pipeline funnel, win rate and monthly trends.

Amounts are always grouped by currency; currencies are never converted
or mixed, because there is no exchange-rate source in this app.
"""

from datetime import date, timedelta

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Opportunity, Quote
from app.models.opportunity import OpportunityStage
from app.rendering import templates
from app.routers.common import page_ctx

router = APIRouter(tags=["reports"])

STAGE_ORDER = list(OpportunityStage)


def _month_labels():
    today = date.today()
    labels = []
    for i in range(11, -1, -1):
        year = today.year
        month = today.month - i
        while month <= 0:
            month += 12
            year -= 1
        labels.append((year, month))
    return labels


def _funnel_data(db: Session) -> dict:
    by_stage = []
    for stage in STAGE_ORDER:
        opps = (
            db.query(Opportunity)
            .filter(Opportunity.stage == stage)
            .all()
        )
        amounts: dict[str, float] = {}
        for opp in opps:
            if opp.amount is not None:
                amounts[opp.currency] = amounts.get(opp.currency, 0.0) + float(opp.amount)
        by_stage.append(
            {"stage": stage.value, "count": len(opps), "amounts": amounts}
        )

    won = next(s["count"] for s in by_stage if s["stage"] == OpportunityStage.WON.value)
    lost = next(s["count"] for s in by_stage if s["stage"] == OpportunityStage.LOST.value)
    win_rate = (won / (won + lost) * 100) if (won + lost) > 0 else None

    labels = _month_labels()
    counts = {(y, m): 0 for y, m in labels}
    won_amounts: dict[str, dict] = {}
    for y, m, n in (
        db.query(
            func.extract("year", Opportunity.created_at).label("y"),
            func.extract("month", Opportunity.created_at).label("m"),
            func.count(Opportunity.id),
        )
        .group_by("y", "m")
        .all()
    ):
        if (int(y), int(m)) in counts:
            counts[(int(y), int(m))] = n
    for opp in (
        db.query(Opportunity)
        .filter(Opportunity.stage == OpportunityStage.WON)
        .filter(Opportunity.updated_at.isnot(None))
        .all()
    ):
        key = (opp.updated_at.year, opp.updated_at.month)
        if key in counts and opp.amount is not None:
            won_amounts.setdefault(opp.currency, {(y, m): 0.0 for y, m in labels})
            won_amounts[opp.currency][key] += float(opp.amount)
    month_names = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ]
    monthly = {
        "labels": [f"{month_names[m - 1]} {y}" for y, m in labels],
        "new_opportunities": [counts[(y, m)] for y, m in labels],
        "won_amounts": {
            currency: [series[(y, m)] for y, m in labels]
            for currency, series in won_amounts.items()
        },
    }

    horizon = date.today() + timedelta(days=7)
    expiring = []
    for quote in (
        db.query(Quote)
        .filter(Quote.valid_until.isnot(None))
        .filter(Quote.valid_until <= horizon)
        .order_by(Quote.valid_until.asc())
        .all()
    ):
        expiring.append(
            {
                "id": quote.id,
                "quote_number": quote.quote_number,
                "valid_until": quote.valid_until.isoformat(),
                "days_left": (quote.valid_until - date.today()).days,
            }
        )

    open_total: dict[str, float] = {}
    for stage_data in by_stage:
        if stage_data["stage"] in (OpportunityStage.WON.value, OpportunityStage.LOST.value):
            continue
        for currency, amount in stage_data["amounts"].items():
            open_total[currency] = open_total.get(currency, 0.0) + amount

    # Channel funnel: where deals come from and how each channel
    # converts. "" (not recorded) groups under 未标注.
    by_source_map: dict[str, dict] = {}
    for opp in db.query(Opportunity).all():
        key = (opp.source or "").strip() or "未标注"
        row = by_source_map.setdefault(
            key, {"source": key, "total": 0, "open": 0, "won": 0, "lost": 0}
        )
        row["total"] += 1
        if opp.stage == OpportunityStage.WON:
            row["won"] += 1
        elif opp.stage == OpportunityStage.LOST:
            row["lost"] += 1
        else:
            row["open"] += 1
    by_source = sorted(
        by_source_map.values(), key=lambda r: (-r["total"], r["source"])
    )
    for row in by_source:
        closed = row["won"] + row["lost"]
        row["win_rate"] = (row["won"] / closed * 100) if closed else None

    return {
        "by_stage": by_stage,
        "by_source": by_source,
        "win_rate": win_rate,
        "won": won,
        "lost": lost,
        "monthly": monthly,
        "expiring_quotes": expiring,
        "open_total": open_total,
    }


@router.get("/reports")
def reports_page(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        request,
        "reports.html",
        page_ctx(request, "reports", funnel=_funnel_data(db)),
    )


@router.get("/api/reports/funnel")
def funnel_api(db: Session = Depends(get_db)):
    return _funnel_data(db)
