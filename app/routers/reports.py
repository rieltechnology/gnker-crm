"""Sales reports — pipeline funnel, win rate and monthly trends.

Amounts are always grouped by currency; currencies are never converted
or mixed, because there is no exchange-rate source in this app.
"""

from datetime import date, datetime, timedelta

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
        stays = []
        for opp in opps:
            since = opp.stage_changed_at or opp.updated_at or opp.created_at
            if since is not None:
                stays.append(max((datetime.utcnow() - since).total_seconds(), 0) / 86400)
        by_stage.append(
            {"stage": stage.value, "count": len(opps), "amounts": amounts,
             "avg_stay_days": (sum(stays) / len(stays)) if stays else None}
        )

    total_opps = sum(s["count"] for s in by_stage) or 1
    for s in by_stage:
        s["pct"] = round(s["count"] / total_opps * 100, 1)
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
        # Lower bound too: long-expired quotes are not "expiring soon",
        # and cap the list so the page cannot grow unbounded.
        .filter(Quote.valid_until >= date.today())
        .filter(Quote.valid_until <= horizon)
        .order_by(Quote.valid_until.asc())
        .limit(50)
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


def _extra_reports(db, start, end, current_user=None):
    """Staff workload + first-response trend within [start, end]."""
    from datetime import datetime as _dt, time as _time

    from app.models import (Task, User, WhatsappConversation,
                            WhatsappMessage)
    from app.models.mail import MessageDirection
    from app.models.task import TaskStatus

    start_dt = _dt.combine(start, _time.min)
    end_dt = _dt.combine(end, _time.max)
    staff = []
    staff_users = db.query(User).filter(User.is_active == True).all()  # noqa: E712
    if current_user is not None and getattr(current_user, "sees_own_only", False):
        # Sales/readonly see only their own row, never colleagues'.
        staff_users = [u for u in staff_users if u.id == current_user.id]
    for user in staff_users:
        opps = (db.query(Opportunity)
                .filter(Opportunity.owner_user_id == user.id,
                        Opportunity.created_at >= start_dt,
                        Opportunity.created_at <= end_dt).all())
        won = [o for o in opps if o.stage == OpportunityStage.WON]
        tasks_done = (db.query(Task)
                      .filter(Task.owner_user_id == user.id,
                              Task.status == TaskStatus.DONE).count())
        staff.append({"name": user.display_name or user.email,
                      "role": user.role_label, "opps": len(opps),
                      "won": len(won), "tasks_done": tasks_done,
                      "tasks_done_cumulative": True})
    # WhatsApp first-response minutes per week (honest zeros).
    weeks = []
    cursor = start
    while cursor <= end and len(weeks) < 12:
        weeks.append(cursor)
        cursor += timedelta(days=7)
    trend = []
    convs = db.query(WhatsappConversation).all()
    for week_start in weeks:
        week_end = week_start + timedelta(days=7)
        samples = []
        for conv in convs:
            msgs = (db.query(WhatsappMessage)
                    .filter(WhatsappMessage.account_id == conv.account_id,
                            WhatsappMessage.wa_id == conv.wa_id)
                    .order_by(WhatsappMessage.id).all())
            first_in = next((m for m in msgs
                             if m.direction == MessageDirection.INCOMING), None)
            if not first_in or not first_in.created_at:
                continue
            if not (week_start <= first_in.created_at.date() < week_end):
                continue
            reply = next((m for m in msgs if m.id > first_in.id
                          and m.direction != MessageDirection.INCOMING), None)
            if reply and reply.created_at:
                samples.append((reply.created_at - first_in.created_at)
                               .total_seconds() / 60)
        trend.append({"week": week_start.isoformat(),
                      "median_minutes": (sorted(samples)[len(samples) // 2]
                                         if samples else None),
                      "samples": len(samples)})
    return {"staff": staff, "response_trend": trend,
            "start": start.isoformat(), "end": end.isoformat()}


@router.get("/reports")
def reports_page(request: Request, start: str = "", end: str = "",
                 db: Session = Depends(get_db)):
    today = date.today()
    try:
        start_d = date.fromisoformat(start) if start else today - timedelta(days=84)
    except ValueError:
        start_d = today - timedelta(days=84)
    try:
        end_d = date.fromisoformat(end) if end else today
    except ValueError:
        end_d = today
    return templates.TemplateResponse(
        request,
        "reports.html",
        page_ctx(request, "reports", funnel=_funnel_data(db),
                 funnel_extra=_funnel_reports(db),
                 extra=_extra_reports(
                     db, start_d, end_d,
                     current_user=getattr(request.state, "user", None),
                 )),
    )


@router.get("/api/reports/funnel")
def funnel_api(db: Session = Depends(get_db)):
    return _funnel_data(db)


def _funnel_reports(db):
    from app.services import funnel

    return {
        "acquisition": funnel.acquisition_funnel(db),
        "ab": funnel.ab_stats(db),
        "lost_reasons": funnel.lost_reason_stats(db),
        "weighted": funnel.weighted_pipeline(db),
    }
