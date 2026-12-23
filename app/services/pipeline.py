"""Pipeline overview data for the dashboard home.

The CRM is organized as one B2B pipeline:

    获客 → 触达 → 询盘 → 报价 → 样品 → 成交

This module counts what is sitting at each stage right now, and
which open opportunities have been stuck (no update for 7+ days),
so the home page shows the whole line — and its blockages — at a
glance. The overview counts are read-only; the stage-advance
actions below it (stuck follow-up tasks, one-click quote/sample)
write. Stage definitions stay in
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
    try:
        from app.models import AcquisitionCandidate, CandidateStatus
        from app.services import icp as _icp

        # High-score = at/above the approve threshold (default
        # 70): the candidates a human should review first.
        _threshold = int(_icp.load_icp(db).get("approve_threshold", 70))
        _high_candidates = (
            db.query(func.count(AcquisitionCandidate.id))
            .filter(
                AcquisitionCandidate.status == CandidateStatus.PENDING,
                AcquisitionCandidate.icp_score >= _threshold,
            )
            .scalar()
            or 0
        )
        _since24 = datetime.utcnow() - timedelta(hours=24)
        _auto_approved_24h = (
            db.query(func.count(AcquisitionLead.id))
            .filter(
                AcquisitionLead.created_at >= _since24,
                AcquisitionLead.notes.contains("自动通过（ICP≥70·邮箱已验证）"),
            )
            .scalar()
            or 0
        )
        _retailer_new_high_24h = (
            db.query(func.count(AcquisitionCandidate.id))
            .filter(
                AcquisitionCandidate.discovered_at >= _since24,
                AcquisitionCandidate.icp_score >= 60,
                AcquisitionCandidate.buyer_type == "小零售商",
            )
            .scalar()
            or 0
        )
    except Exception:
        _high_candidates = 0
        _auto_approved_24h = 0
        _retailer_new_high_24h = 0
    stages = [
        {
            "key": "leads",
            "label": "获客",
            "count": db.query(func.count(AcquisitionLead.id)).scalar() or 0,
            # The count is always visible (quiet 0 state included);
            # the alert + review link appear only when > 0.
            "sub": f"线索 · 待审高分候选 {_high_candidates}",
            "href": "/acquisition/candidates" if _high_candidates else "/acquisition/leads",
            "alert": f"{_high_candidates} 家高分候选待审" if _high_candidates else "",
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
    return {
        "stages": stages,
        "stuck": stuck,
        "stuck_total": stuck_total,
        "high_candidates": _high_candidates,
        "auto_approved_24h": _auto_approved_24h,
        "retailer_new_high_24h": _retailer_new_high_24h,
    }


# ---- Stage-advance actions (pipeline B) ----

STUCK_TASK_PREFIX = "跟进卡住的商机："

# Marker the workflow engine stamps into the notes of its stale-deal
# tasks (app/services/workflows.py). One definition, shared: the
# dashboard/board hook and the daily workflow both run
# ensure_stuck_followup_tasks below, so the two paths can never
# create duplicate tasks for the same stuck deal.
STALE_TASK_MARKER = "[workflow:stale-opportunity]"

# Forward-only stage advances for the one-click actions: creating a
# quote/sample never moves a deal backward, and closed deals keep
# their stage (a reorder quote on a won deal is fine).
_QUOTE_ADVANCE_FROM = {OpportunityStage.INQUIRY, OpportunityStage.CONFIRMED}
_SAMPLE_ADVANCE_FROM = {
    OpportunityStage.INQUIRY,
    OpportunityStage.CONFIRMED,
    OpportunityStage.QUOTE_SENT,
}


def _stuck_cutoff(now: datetime) -> datetime:
    return now - timedelta(days=STUCK_DAYS)


def _is_stuck_task(task) -> bool:
    """A task owned by the stuck-deal rule, whichever path created it:
    this module's title prefix, or the workflow marker in the notes."""
    return task.title.startswith(STUCK_TASK_PREFIX) or STALE_TASK_MARKER in (
        task.notes or ""
    )


def ensure_stuck_followup_tasks(db: Session, now: datetime | None = None) -> dict:
    """Turn stuck opportunities into follow-up tasks, retire the
    tasks once the opportunity moves again, and sweep orphan tasks
    whose linked record no longer exists.

    Idempotent: an opportunity gets at most one open stuck-task,
    matched across both creation paths (title prefix or workflow
    marker), so manual tasks on the same opportunity are untouched.
    When the opportunity is updated, won, lost, or deleted, its
    stuck-task completes itself on the next run. Open tasks pointing
    at a deleted opportunity/quote/sample complete too — a follow-up
    for a record that is gone can never be acted on. Runs on
    dashboard/board loads and from the daily stale-opportunity
    workflow; creating a task never touches the opportunity's
    updated_at, so this cannot loop.
    """
    from app.models import Task
    from app.models.task import TaskStatus
    from app.services.permissions import current_user_ctx

    # A sales/readonly page load must never write (and must never
    # retire other people's tasks through the ownership filter):
    # stuck-task upkeep runs from manager/admin loads and the
    # daily workflow (no user context) only.
    ctx = current_user_ctx()
    if ctx is not None and ctx[1] in ("sales", "readonly"):
        return {"created": 0, "completed": 0}

    now = now or datetime.utcnow()
    cutoff = _stuck_cutoff(now)
    today = now.date()
    created = 0
    completed = 0

    stuck_rows = (
        db.query(Opportunity, Company.name)
        .execution_options(skip_ownership_filter=True)
        .join(Company, Opportunity.company_id == Company.id)
        .filter(
            Opportunity.stage.in_(OPEN_STAGES),
            Opportunity.updated_at < cutoff,
            Opportunity.deleted_at.is_(None),
        )
        .all()
    )
    stuck_ids = set()
    open_opp_tasks = (
        db.query(Task)
        .execution_options(skip_ownership_filter=True)
        .filter(
            Task.related_type == "opportunity",
            Task.status == TaskStatus.OPEN,
        )
        .all()
    )
    stuck_task_by_opp = {}
    for task in open_opp_tasks:
        if _is_stuck_task(task):
            stuck_task_by_opp.setdefault(task.related_id, []).append(task)

    for opp, company_name in stuck_rows:
        stuck_ids.add(opp.id)
        if opp.id in stuck_task_by_opp:
            continue
        days = (now - opp.updated_at).days if opp.updated_at else STUCK_DAYS
        db.add(
            Task(
                title=f"{STUCK_TASK_PREFIX}{opp.title}",
                status=TaskStatus.OPEN,
                due_date=today,
                related_type="opportunity",
                related_id=opp.id,
                owner_user_id=opp.owner_user_id,
                notes=(
                    f"{STALE_TASK_MARKER} 商机「{opp.title}」（{company_name}）"
                    f"已 {days} 天未更新（阶段：{opp.stage.value}）。"
                    "跟进后更新商机，此任务会自动完成。"
                ),
            )
        )
        created += 1

    # Retire stuck-tasks whose deal moved, closed, or was deleted.
    for opp_id, tasks in stuck_task_by_opp.items():
        if opp_id not in stuck_ids:
            for task in tasks:
                task.status = TaskStatus.DONE
                completed += 1

    # Orphan sweep: open tasks linked to records that no longer exist.
    existing_ids = {
        "opportunity": {row[0] for row in db.query(Opportunity.id)
                        .filter(Opportunity.deleted_at.is_(None)).all()},
        "quote": {row[0] for row in db.query(Quote.id).all()},
        "sample": {row[0] for row in db.query(Sample.id).all()},
    }
    orphans = (
        db.query(Task)
        .execution_options(skip_ownership_filter=True)
        .filter(
            Task.status == TaskStatus.OPEN,
            Task.related_type.in_(list(existing_ids)),
            Task.related_id.isnot(None),
        )
        .all()
    )
    for task in orphans:
        # Sessions run with autoflush off: a task retired above is
        # still OPEN in the database until commit, so this query can
        # return it again. The identity-mapped object already shows
        # DONE — never count it twice.
        if task.status != TaskStatus.OPEN:
            continue
        if task.related_id not in existing_ids[task.related_type]:
            task.status = TaskStatus.DONE
            completed += 1

    if created or completed:
        db.commit()
    return {"created": created, "completed": completed}


def _next_quote_number(db: Session) -> str:
    """RL-YYYY-NNN (owner ruling 2026-12-22; old Q- numbers kept)."""
    year = datetime.utcnow().year
    prefix = f"RL-{year}-"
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


def create_quote_for_opportunity(db: Session, opp: Opportunity,
                                 creator_id: int | None = None) -> Quote:
    """One-click quote: prefilled from the opportunity, stage advanced
    to 报价已发 when the deal is still before that stage. Owner is
    inherited from the opportunity, else the creator."""
    quote = Quote(
        opportunity_id=opp.id,
        quote_number=_next_quote_number(db),
        amount=opp.amount,
        currency=(opp.currency or "USD"),
        owner_user_id=opp.owner_user_id or creator_id,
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


def create_sample_for_opportunity(db: Session, opp: Opportunity,
                                  creator_id: int | None = None) -> Sample:
    """One-click sample: linked to the opportunity, stage advanced to
    样品已发 when the deal is still before that stage. Product name is
    left blank for the edit page (the opportunity title is not a
    product name)."""
    sample = Sample(
        opportunity_id=opp.id,
        product_name="",
        quantity=1,
        currency=(opp.currency or "USD"),
        owner_user_id=opp.owner_user_id or creator_id,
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
