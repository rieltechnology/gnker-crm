"""Workflow engine — the two rules rebuilt from Twenty.

Runs inside the existing worker loop (app/worker.py); no extra service.
Each execution is idempotent: before creating a follow-up task it checks
for an open task carrying the same workflow marker for the same record,
so a re-run never duplicates tasks.

- stale-opportunity-7d (daily): opportunities untouched for 7+ days
  whose stage is not 成交/丢单 get a follow-up task due today.
  (Twenty: CRON daily 00:00, FIND_RECORDS on opportunity + CREATE_RECORD
  task.)
- quote-sample-followup (hourly): a quote that was issued, or a sample
  that was shipped (shipped_date set), gets a follow-up task due 3 days
  after the event. Quote/Sample have no "sent" status field, so creation
  (quote) and shipped_date (sample) are the trigger points.
  (Twenty: DATABASE_EVENT on opportunity.stage -> PROPOSAL/MEETING +
  CREATE_RECORD task. The gnker-crm equivalent watches the quote/sample
  records themselves, because creating a quote or shipping a sample does
  not move the opportunity stage in this app.)
- quote-expiry (daily): a quote whose valid_until falls within the
  next 3 days (or lapsed within the last 7) on a still-open deal gets
  a chase task due today; extending the validity or closing the deal
  retires it.
- sample-feedback (daily): a sample shipped 10+ days ago with no
  feedback recorded gets a chase task; recording feedback (or closing
  the deal) retires it. Distinct from the +3-day follow-up above:
  that one asks "did it arrive", this one asks "what did they say".
"""

from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from app.models import Opportunity, Quote, Sample, Task, Workflow, WorkflowRun
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus

STALE_DAYS = 7
FOLLOWUP_DAYS = 3

# The stale-deal task rule lives in app/services/pipeline.py
# (ensure_stuck_followup_tasks), shared with the dashboard/board
# hook so the two paths dedupe against each other and tasks retire
# when the deal moves. The marker string is defined there.
from app.services.pipeline import STALE_TASK_MARKER, ensure_stuck_followup_tasks

STALE_MARKER = STALE_TASK_MARKER
FOLLOWUP_MARKER = "[workflow:quote-sample-followup]"
EXPIRY_MARKER = "[workflow:quote-expiry]"
FEEDBACK_MARKER = "[workflow:sample-feedback]"

EXPIRY_WARN_DAYS = 3
EXPIRY_GRACE_DAYS = 7
FEEDBACK_AFTER_DAYS = 10
FEEDBACK_WINDOW_DAYS = 90

DEFINITIONS = [
    {
        "key": "stale-opportunity-7d",
        "name": "7天未更新商机跟进提醒",
        "description": "每天检查一次：超过 7 天未更新、且阶段不在成交/丢单的商机，自动建一个跟进任务（已有未完成同类任务的不重复建）。",
        "interval_hours": 24,
    },
    {
        "key": "quote-sample-followup",
        "name": "报价/样品已发自动跟进任务",
        "description": "报价发出或样品寄出后，自动建一个 3 天后到期的跟进任务（已有未完成同类任务的不重复建）。",
        "interval_hours": 1,
    },
    {
        "key": "quote-expiry",
        "name": "报价到期提醒",
        "description": "每天检查一次：报价有效期在 3 天内到期（或刚过期 7 天内）且商机未成交/丢单的，自动建一个当天到期的催办任务；延长有效期或商机关闭后任务自动完成。",
        "interval_hours": 24,
    },
    {
        "key": "sample-feedback",
        "name": "样品反馈追踪",
        "description": "每天检查一次：样品寄出满 10 天仍未记录客户反馈的，自动建一个追踪任务；填了反馈或商机关闭后任务自动完成。",
        "interval_hours": 24,
    },
]


def ensure_workflows(db: Session) -> list[Workflow]:
    """Create the shipped definitions when missing (idempotent)."""
    existing = {w.key: w for w in db.query(Workflow).all()}
    changed = False
    for d in DEFINITIONS:
        if d["key"] not in existing:
            db.add(
                Workflow(
                    key=d["key"],
                    name=d["name"],
                    description=d["description"],
                    enabled=True,
                    interval_hours=d["interval_hours"],
                )
            )
            changed = True
    if changed:
        db.commit()
    return db.query(Workflow).order_by(Workflow.id.asc()).all()


def stale_opportunities(db: Session, now: datetime | None = None) -> list[Opportunity]:
    """Opportunities untouched for STALE_DAYS+ days, still open."""
    now = now or datetime.utcnow()
    cutoff = now - timedelta(days=STALE_DAYS)
    return (
        db.query(Opportunity)
        .filter(Opportunity.updated_at < cutoff)
        .filter(
            Opportunity.stage.notin_(
                [OpportunityStage.WON, OpportunityStage.LOST]
            )
        )
        .order_by(Opportunity.updated_at.asc())
        .all()
    )


def _has_open_task(db: Session, related_type: str, related_id: int, marker: str) -> bool:
    return (
        db.query(Task)
        .filter(
            Task.status == TaskStatus.OPEN,
            Task.related_type == related_type,
            Task.related_id == related_id,
            Task.notes.like(f"%{marker}%"),
        )
        .first()
        is not None
    )


def _create_task(
    db: Session,
    title: str,
    due: date,
    related_type: str,
    related_id: int,
    marker: str,
    detail: str,
) -> None:
    db.add(
        Task(
            title=title,
            status=TaskStatus.OPEN,
            due_date=due,
            related_type=related_type,
            related_id=related_id,
            notes=f"{marker} {detail}",
        )
    )


def run_stale_opportunity(db: Session, now: datetime | None = None) -> int:
    """One pass of the 7-day rule. Returns tasks created.

    Delegates to pipeline.ensure_stuck_followup_tasks, which also
    retires tasks whose deal moved or closed and sweeps orphans —
    the workflow and the dashboard hook share one implementation.
    """
    return ensure_stuck_followup_tasks(db, now=now)["created"]


def run_quote_sample_followup(db: Session, now: datetime | None = None) -> int:
    """One pass of the quote/sample rule. Returns tasks created.

    Only quotes created and samples shipped in the last 7 days are
    considered: the rule fires on the send event, so older records must
    not flood the task list with stale follow-ups on the first run.
    """
    now = now or datetime.utcnow()
    cutoff = now - timedelta(days=7)
    created = 0
    for quote in (
        db.query(Quote)
        .filter(Quote.created_at >= cutoff)
        .order_by(Quote.id.asc())
        .all()
    ):
        if _has_open_task(db, "quote", quote.id, FOLLOWUP_MARKER):
            continue
        opp = quote.opportunity
        company = opp.company.name if opp and opp.company else ""
        due = (quote.created_at or now).date() + timedelta(days=FOLLOWUP_DAYS)
        _create_task(
            db,
            title=f"跟进报价 {quote.quote_number}",
            due=due,
            related_type="quote",
            related_id=quote.id,
            marker=FOLLOWUP_MARKER,
            detail=(
                f"报价 {quote.quote_number}{f'（{company}）' if company else ''}"
                "已发出，跟进客户反馈。"
            ),
        )
        created += 1
    recent = cutoff.date()
    for sample in (
        db.query(Sample)
        .filter(Sample.shipped_date.isnot(None))
        .filter(Sample.shipped_date >= recent)
        .order_by(Sample.id.asc())
        .all()
    ):
        if _has_open_task(db, "sample", sample.id, FOLLOWUP_MARKER):
            continue
        opp = sample.opportunity
        company = opp.company.name if opp and opp.company else ""
        due = sample.shipped_date + timedelta(days=FOLLOWUP_DAYS)
        _create_task(
            db,
            title=f"跟进样品 {sample.product_name}",
            due=due,
            related_type="sample",
            related_id=sample.id,
            marker=FOLLOWUP_MARKER,
            detail=(
                f"样品 {sample.product_name}{f'（{company}）' if company else ''}"
                f"已于 {sample.shipped_date.isoformat()} 寄出，跟进客户反馈。"
            ),
        )
        created += 1
    if created:
        db.commit()
    return created


def _retire_marker_tasks(
    db: Session, related_type: str, marker: str, valid_ids: set[int]
) -> int:
    """Complete open marker tasks whose record left the rule's scope
    (condition cleared, deal closed, or record deleted)."""
    retired = 0
    tasks = (
        db.query(Task)
        .filter(
            Task.status == TaskStatus.OPEN,
            Task.related_type == related_type,
            Task.notes.like(f"%{marker}%"),
        )
        .all()
    )
    for task in tasks:
        if task.related_id not in valid_ids:
            task.status = TaskStatus.DONE
            retired += 1
    return retired


def _deal_open(opp: Opportunity | None) -> bool:
    return opp is None or opp.stage not in (
        OpportunityStage.WON,
        OpportunityStage.LOST,
    )


def run_quote_expiry(db: Session, now: datetime | None = None) -> int:
    """One pass of the quote-expiry rule. Returns tasks created.

    A quote is in scope while its valid_until is within
    [today - EXPIRY_GRACE_DAYS, today + EXPIRY_WARN_DAYS] and its
    deal is still open (or it has no deal). Leaving the window —
    validity extended, deal won/lost, quote deleted — retires the
    chase task on the next pass.
    """
    now = now or datetime.utcnow()
    today = now.date()
    window_start = today - timedelta(days=EXPIRY_GRACE_DAYS)
    window_end = today + timedelta(days=EXPIRY_WARN_DAYS)
    created = 0
    in_scope: set[int] = set()
    for quote in (
        db.query(Quote)
        .filter(Quote.valid_until.isnot(None))
        .filter(Quote.valid_until >= window_start)
        .filter(Quote.valid_until <= window_end)
        .order_by(Quote.id.asc())
        .all()
    ):
        opp = quote.opportunity
        if not _deal_open(opp):
            continue
        in_scope.add(quote.id)
        if _has_open_task(db, "quote", quote.id, EXPIRY_MARKER):
            continue
        company = opp.company.name if opp and opp.company else ""
        expired = quote.valid_until < today
        title = (
            f"报价已过期：{quote.quote_number}（{quote.valid_until.isoformat()}）"
            if expired
            else f"报价即将到期：{quote.quote_number}（{quote.valid_until.isoformat()}）"
        )
        _create_task(
            db,
            title=title,
            due=today,
            related_type="quote",
            related_id=quote.id,
            marker=EXPIRY_MARKER,
            detail=(
                f"报价 {quote.quote_number}{f'（{company}）' if company else ''}"
                f"有效期至 {quote.valid_until.isoformat()}，"
                + ("已过期，尽快确认客户意向或重新报价。" if expired else "即将到期，尽快跟进客户确认。")
            ),
        )
        created += 1
    retired = _retire_marker_tasks(db, "quote", EXPIRY_MARKER, in_scope)
    if created or retired:
        db.commit()
    return created


def run_sample_feedback(db: Session, now: datetime | None = None) -> int:
    """One pass of the sample-feedback rule. Returns tasks created.

    A sample is in scope while it was shipped between
    FEEDBACK_AFTER_DAYS and FEEDBACK_WINDOW_DAYS ago, has no feedback
    recorded, and its deal is still open. Recording feedback (or the
    deal closing) retires the chase task on the next pass.
    """
    now = now or datetime.utcnow()
    today = now.date()
    shipped_before = today - timedelta(days=FEEDBACK_AFTER_DAYS)
    shipped_after = today - timedelta(days=FEEDBACK_WINDOW_DAYS)
    created = 0
    in_scope: set[int] = set()
    for sample in (
        db.query(Sample)
        .filter(Sample.shipped_date.isnot(None))
        .filter(Sample.shipped_date <= shipped_before)
        .filter(Sample.shipped_date >= shipped_after)
        .order_by(Sample.id.asc())
        .all()
    ):
        if (sample.feedback or "").strip():
            continue
        opp = sample.opportunity
        if not _deal_open(opp):
            continue
        in_scope.add(sample.id)
        if _has_open_task(db, "sample", sample.id, FEEDBACK_MARKER):
            continue
        company = opp.company.name if opp and opp.company else ""
        days = (today - sample.shipped_date).days
        name = sample.product_name.strip() or f"样品 #{sample.id}"
        _create_task(
            db,
            title=f"追踪样品反馈：{name}",
            due=today,
            related_type="sample",
            related_id=sample.id,
            marker=FEEDBACK_MARKER,
            detail=(
                f"样品 {name}{f'（{company}）' if company else ''}"
                f"已于 {sample.shipped_date.isoformat()} 寄出（{days} 天），"
                "仍未记录客户反馈，追踪一下测试结果。"
            ),
        )
        created += 1
    retired = _retire_marker_tasks(db, "sample", FEEDBACK_MARKER, in_scope)
    if created or retired:
        db.commit()
    return created


_HANDLERS = {
    "stale-opportunity-7d": run_stale_opportunity,
    "quote-sample-followup": run_quote_sample_followup,
    "quote-expiry": run_quote_expiry,
    "sample-feedback": run_sample_feedback,
}


def run_workflow(db: Session, workflow: Workflow, now: datetime | None = None) -> int:
    """Run one enabled workflow now (interval is enforced by the caller
    for scheduled runs; manual runs bypass it). Returns tasks created."""
    now = now or datetime.utcnow()
    handler = _HANDLERS.get(workflow.key)
    if handler is None:
        db.add(
            WorkflowRun(
                workflow_id=workflow.id,
                ran_at=now,
                tasks_created=0,
                status="error",
                note=f"未知的工作流 key：{workflow.key}，没有对应的执行逻辑。",
            )
        )
        workflow.last_run_at = now
        db.commit()
        return 0
    created = handler(db, now)
    db.add(
        WorkflowRun(
            workflow_id=workflow.id,
            ran_at=now,
            tasks_created=created,
            status="ok",
            note=f"新建跟进任务 {created} 个。" if created else "没有需要跟进的记录。",
        )
    )
    workflow.last_run_at = now
    db.commit()
    return created


def run_workflows(db: Session, now: datetime | None = None) -> list[tuple[Workflow, int]]:
    """Run every enabled workflow whose interval has elapsed.

    Returns [(workflow, tasks_created)] for the workflows that ran.
    Disabled workflows and ones inside their interval are skipped
    without a run row.
    """
    now = now or datetime.utcnow()
    ensure_workflows(db)
    ran = []
    for workflow in db.query(Workflow).order_by(Workflow.id.asc()).all():
        if not workflow.enabled:
            continue
        if (
            workflow.interval_hours > 0
            and workflow.last_run_at is not None
            and (now - workflow.last_run_at) < timedelta(hours=workflow.interval_hours)
        ):
            continue
        ran.append((workflow, run_workflow(db, workflow, now)))
    return ran
