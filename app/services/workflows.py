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
"""

from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from app.models import Opportunity, Quote, Sample, Task, Workflow, WorkflowRun
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus

STALE_DAYS = 7
FOLLOWUP_DAYS = 3

STALE_MARKER = "[workflow:stale-opportunity]"
FOLLOWUP_MARKER = "[workflow:quote-sample-followup]"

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
    """One pass of the 7-day rule. Returns tasks created."""
    now = now or datetime.utcnow()
    created = 0
    for opp in stale_opportunities(db, now):
        if _has_open_task(db, "opportunity", opp.id, STALE_MARKER):
            continue
        company = opp.company.name if opp.company else ""
        _create_task(
            db,
            title=f"跟进商机：{opp.title}（7 天未更新）",
            due=now.date(),
            related_type="opportunity",
            related_id=opp.id,
            marker=STALE_MARKER,
            detail=f"商机「{opp.title}」{f'（{company}）' if company else ''}超过 7 天未更新，自动提醒跟进。",
        )
        created += 1
    if created:
        db.commit()
    return created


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


_HANDLERS = {
    "stale-opportunity-7d": run_stale_opportunity,
    "quote-sample-followup": run_quote_sample_followup,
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
