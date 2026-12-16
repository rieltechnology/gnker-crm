"""Pipeline overview data for the dashboard home.

The CRM is organized as one B2B pipeline:

    获客 → 触达 → 询盘 → 报价 → 样品 → 成交

This module counts what is sitting at each stage right now, and
which open opportunities have been stuck (no update for 7+ days),
so the home page shows the whole line — and its blockages — at a
glance. Read-only. Stage definitions stay in
app/models/opportunity.py; the kanban board keeps owning stage
moves.
"""

from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import AcquisitionLead, Company, Opportunity, Quote, Sample
from app.models.opportunity import OpportunityStage

STUCK_DAYS = 7

OPEN_STAGES = [
    OpportunityStage.INQUIRY,
    OpportunityStage.CONFIRMED,
    OpportunityStage.QUOTE_SENT,
    OpportunityStage.SAMPLE_SENT,
    OpportunityStage.NEGOTIATION,
]


def _stage_counts(db: Session) -> dict:
    counts = {stage: 0 for stage in OpportunityStage}
    rows = (
        db.query(Opportunity.stage, func.count(Opportunity.id))
        .group_by(Opportunity.stage)
        .all()
    )
    for stage, n in rows:
        counts[stage] = n
    return counts


def _stuck_opportunities(db: Session, limit: int = 5) -> list[dict]:
    """Open opportunities with no update for STUCK_DAYS+, oldest first."""
    now = datetime.utcnow()
    cutoff = now - timedelta(days=STUCK_DAYS)
    rows = (
        db.query(Opportunity, Company.name)
        .join(Company, Opportunity.company_id == Company.id)
        .filter(
            Opportunity.stage.in_(OPEN_STAGES),
            Opportunity.updated_at < cutoff,
        )
        .order_by(Opportunity.updated_at.asc())
        .limit(limit)
        .all()
    )
    stuck = []
    for opp, company_name in rows:
        days = (now - opp.updated_at).days if opp.updated_at else STUCK_DAYS
        stuck.append(
            {
                "id": opp.id,
                "title": opp.title,
                "company": company_name,
                "stage": opp.stage.value,
                "days": days,
            }
        )
    return stuck


def pipeline_overview(db: Session, *, mail_unread: int = 0, replies_unread: int = 0) -> dict:
    """Counts for the six pipeline stages plus the stuck list.

    mail_unread / replies_unread come from the request state the auth
    middleware already computed (warm-up mail excluded), so the strip
    and the sidebar badges always agree.
    """
    counts = _stage_counts(db)
    stuck = _stuck_opportunities(db)
    stuck_total = (
        db.query(func.count(Opportunity.id))
        .filter(
            Opportunity.stage.in_(OPEN_STAGES),
            Opportunity.updated_at < datetime.utcnow() - timedelta(days=STUCK_DAYS),
        )
        .scalar()
        or 0
    )
    stages = [
        {
            "key": "leads",
            "label": "获客",
            "count": db.query(func.count(AcquisitionLead.id)).scalar() or 0,
            "sub": "线索 · 找客户/开发信",
            "href": "/acquisition",
            "alert": "",
        },
        {
            "key": "outreach",
            "label": "触达",
            "count": mail_unread,
            "sub": f"未读邮件 · 回信 {replies_unread}",
            "href": "/mail",
            "alert": "",
        },
        {
            "key": "inquiry",
            "label": "询盘",
            "count": counts[OpportunityStage.INQUIRY]
            + counts[OpportunityStage.CONFIRMED],
            "sub": f"已确认 {counts[OpportunityStage.CONFIRMED]}",
            "href": "/opportunities/board",
            "alert": f"{stuck_total} 个停留 >{STUCK_DAYS} 天" if stuck_total else "",
        },
        {
            "key": "quote",
            "label": "报价",
            "count": counts[OpportunityStage.QUOTE_SENT],
            "sub": f"报价单共 {db.query(func.count(Quote.id)).scalar() or 0}",
            "href": "/quotes",
            "alert": "",
        },
        {
            "key": "sample",
            "label": "样品",
            "count": counts[OpportunityStage.SAMPLE_SENT],
            "sub": f"样品单共 {db.query(func.count(Sample.id)).scalar() or 0}",
            "href": "/samples",
            "alert": "",
        },
        {
            "key": "won",
            "label": "成交",
            "count": counts[OpportunityStage.WON],
            "sub": f"谈判 {counts[OpportunityStage.NEGOTIATION]} · 丢单 {counts[OpportunityStage.LOST]}",
            "href": "/opportunities",
            "alert": "",
        },
    ]
    return {"stages": stages, "stuck": stuck, "stuck_total": stuck_total}


# ---- Stage-advance actions (pipeline B) ----

STUCK_TASK_PREFIX = "跟进卡住的商机："

# Forward-only stage advances for the one-click actions: creating a
# quote/sample never moves a deal backward, and closed deals keep
# their stage (a reorder quote on a won deal is fine).
_QUOTE_ADVANCE_FROM = {OpportunityStage.INQUIRY, OpportunityStage.CONFIRMED}
_SAMPLE_ADVANCE_FROM = {
    OpportunityStage.INQUIRY,
    OpportunityStage.CONFIRMED,
    OpportunityStage.QUOTE_SENT,
}


def _stuck_cutoff() -> datetime:
    return datetime.utcnow() - timedelta(days=STUCK_DAYS)


def ensure_stuck_followup_tasks(db: Session) -> dict:
    """Turn stuck opportunities into follow-up tasks, and retire the
    tasks once the opportunity moves again.

    Idempotent: an opportunity gets at most one open stuck-task
    (matched by related_type/related_id + title prefix, so manual
    tasks on the same opportunity are untouched). When the
    opportunity is updated, won, lost, or deleted, its stuck-task
    completes itself on the next run. Runs on dashboard/board loads;
    creating a task never touches the opportunity's updated_at, so
    this cannot loop.
    """
    from app.models import Task
    from app.models.task import TaskStatus

    cutoff = _stuck_cutoff()
    today = datetime.utcnow().date()
    created = 0
    completed = 0

    stuck_rows = (
        db.query(Opportunity, Company.name)
        .join(Company, Opportunity.company_id == Company.id)
        .filter(
            Opportunity.stage.in_(OPEN_STAGES),
            Opportunity.updated_at < cutoff,
        )
        .all()
    )
    stuck_ids = set()
    for opp, company_name in stuck_rows:
        stuck_ids.add(opp.id)
        existing = (
            db.query(Task)
            .filter(
                Task.related_type == "opportunity",
                Task.related_id == opp.id,
                Task.status == TaskStatus.OPEN,
                Task.title.like(STUCK_TASK_PREFIX + "%"),
            )
            .first()
        )
        if existing is not None:
            continue
        days = (datetime.utcnow() - opp.updated_at).days if opp.updated_at else STUCK_DAYS
        db.add(
            Task(
                title=f"{STUCK_TASK_PREFIX}{opp.title}",
                status=TaskStatus.OPEN,
                due_date=today,
                related_type="opportunity",
                related_id=opp.id,
                notes=(
                    f"商机「{opp.title}」（{company_name}）已 {days} 天未更新"
                    f"（阶段：{opp.stage.value}）。跟进后更新商机，此任务会自动完成。"
                ),
            )
        )
        created += 1

    open_stuck_tasks = (
        db.query(Task)
        .filter(
            Task.related_type == "opportunity",
            Task.status == TaskStatus.OPEN,
            Task.title.like(STUCK_TASK_PREFIX + "%"),
        )
        .all()
    )
    for task in open_stuck_tasks:
        if task.related_id not in stuck_ids:
            task.status = TaskStatus.DONE
            completed += 1

    if created or completed:
        db.commit()
    return {"created": created, "completed": completed}


def _next_quote_number(db: Session) -> str:
    """Q-YYYY-NNN, sequential within the year, skipping taken numbers."""
    year = datetime.utcnow().year
    prefix = f"Q-{year}-"
    n = (
        db.query(func.count(Quote.id))
        .filter(Quote.quote_number.like(prefix + "%"))
        .scalar()
        or 0
    )
    while True:
        n += 1
        candidate = f"{prefix}{n:03d}"
        if not db.query(Quote.id).filter(Quote.quote_number == candidate).first():
            return candidate


def _advance_stage(opp: Opportunity, target: OpportunityStage, allowed_from: set) -> bool:
    if opp.stage in allowed_from:
        opp.stage = target
        return True
    return False


def _append_note(opp: Opportunity, text: str) -> None:
    stamp = datetime.utcnow().date().isoformat()
    opp.notes = (opp.notes or "") + f"\n\n[{stamp}] {text}"


def create_quote_for_opportunity(db: Session, opp: Opportunity) -> Quote:
    """One-click quote: prefilled from the opportunity, stage advanced
    to 报价已发 when the deal is still before that stage."""
    quote = Quote(
        opportunity_id=opp.id,
        quote_number=_next_quote_number(db),
        amount=opp.amount,
        currency=(opp.currency or "USD"),
    )
    db.add(quote)
    advanced = _advance_stage(opp, OpportunityStage.QUOTE_SENT, _QUOTE_ADVANCE_FROM)
    _append_note(
        opp,
        f"一键生成报价 {quote.quote_number}"
        + ("，阶段推进到报价已发。" if advanced else "。"),
    )
    db.commit()
    db.refresh(quote)
    return quote


def create_sample_for_opportunity(db: Session, opp: Opportunity) -> Sample:
    """One-click sample: linked to the opportunity, stage advanced to
    样品已发 when the deal is still before that stage. Product name is
    left blank for the edit page (the opportunity title is not a
    product name)."""
    sample = Sample(
        opportunity_id=opp.id,
        product_name="",
        quantity=1,
        currency=(opp.currency or "USD"),
    )
    db.add(sample)
    advanced = _advance_stage(opp, OpportunityStage.SAMPLE_SENT, _SAMPLE_ADVANCE_FROM)
    _append_note(
        opp,
        "一键生成样品单" + ("，阶段推进到样品已发。" if advanced else "。"),
    )
    db.commit()
    db.refresh(sample)
    return sample
