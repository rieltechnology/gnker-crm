"""Pipeline B: stuck follow-up tasks + one-click quote/sample.

Stuck open opportunities (7+ days without an update) become
follow-up tasks automatically and retire when the deal moves.
One-click quote/sample create the record prefilled from the
opportunity and advance the stage forward only.
"""

from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import Company, Opportunity, Quote, Sample, Task
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus
from app.services.pipeline import (
    STUCK_TASK_PREFIX,
    create_quote_for_opportunity,
    create_sample_for_opportunity,
    ensure_stuck_followup_tasks,
)


def _company(db):
    company = Company(name="Acme Trading", website="https://www.acme.test")
    db.add(company)
    db.commit()
    db.refresh(company)
    return company


def _opp(db, company, title, stage, updated_days_ago, amount=None):
    row = Opportunity(
        company_id=company.id,
        title=title,
        stage=stage,
        amount=amount,
        currency="USD",
        updated_at=datetime.utcnow() - timedelta(days=updated_days_ago),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_stuck_opp_gets_followup_task_once():
    db = SessionLocal()
    company = _company(db)
    stuck = _opp(db, company, "卡住的询盘", OpportunityStage.INQUIRY, 20)
    _opp(db, company, "新鲜询盘", OpportunityStage.INQUIRY, 1)
    _opp(db, company, "已成交旧单", OpportunityStage.WON, 40)

    result = ensure_stuck_followup_tasks(db)
    assert result == {"created": 1, "completed": 0}

    tasks = db.query(Task).filter(Task.related_id == stuck.id).all()
    assert len(tasks) == 1
    assert tasks[0].title.startswith(STUCK_TASK_PREFIX)
    assert tasks[0].status == TaskStatus.OPEN
    assert tasks[0].due_date == datetime.utcnow().date()
    assert "20 天" in tasks[0].notes

    # Idempotent: a second run creates nothing new.
    assert ensure_stuck_followup_tasks(db) == {"created": 0, "completed": 0}
    db.close()


def test_stuck_task_completes_when_deal_moves():
    db = SessionLocal()
    company = _company(db)
    stuck = _opp(db, company, "卡住的询盘", OpportunityStage.INQUIRY, 20)
    ensure_stuck_followup_tasks(db)

    # The user follows up: stage moves, updated_at refreshes.
    stuck.stage = OpportunityStage.CONFIRMED
    stuck.updated_at = datetime.utcnow()
    db.commit()

    result = ensure_stuck_followup_tasks(db)
    assert result == {"created": 0, "completed": 1}
    task = db.query(Task).filter(Task.related_id == stuck.id).first()
    assert task.status == TaskStatus.DONE
    db.close()


def test_one_click_quote_advances_stage_and_numbers():
    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company, "K500 询盘", OpportunityStage.CONFIRMED, 0, amount=1200)

    quote = create_quote_for_opportunity(db, opp)
    year = datetime.utcnow().year
    assert quote.quote_number == f"RL-{year}-001"
    assert quote.opportunity_id == opp.id
    assert float(quote.amount) == 1200
    db.refresh(opp)
    assert opp.stage == OpportunityStage.QUOTE_SENT
    assert f"一键生成报价 RL-{year}-001" in opp.notes

    # A second quote numbers sequentially and keeps the stage.
    quote2 = create_quote_for_opportunity(db, opp)
    assert quote2.quote_number == f"RL-{year}-002"
    db.refresh(opp)
    assert opp.stage == OpportunityStage.QUOTE_SENT
    db.close()


def test_one_click_sample_advances_stage():
    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company, "K801 询盘", OpportunityStage.QUOTE_SENT, 0)

    sample = create_sample_for_opportunity(db, opp)
    assert sample.opportunity_id == opp.id
    assert sample.quantity == 1
    db.refresh(opp)
    assert opp.stage == OpportunityStage.SAMPLE_SENT
    assert "一键生成样品单" in opp.notes
    db.close()


def test_one_click_never_moves_stage_backward():
    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company, "已成交单", OpportunityStage.WON, 0)

    create_quote_for_opportunity(db, opp)
    create_sample_for_opportunity(db, opp)
    db.refresh(opp)
    assert opp.stage == OpportunityStage.WON
    assert db.query(Quote).count() == 1
    assert db.query(Sample).count() == 1
    db.close()


def test_detail_page_buttons_and_endpoints(client):
    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company, "按钮询盘", OpportunityStage.INQUIRY, 0)
    opp_id = opp.id
    db.close()

    resp = client.get(f"/opportunities/{opp_id}")
    assert resp.status_code == 200
    assert "一键生成报价" in resp.text
    assert "一键生成样品" in resp.text

    resp = client.post(f"/opportunities/{opp_id}/quote", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/quotes/")
    assert resp.headers["location"].endswith("/edit")

    resp = client.post(f"/opportunities/{opp_id}/sample", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/samples/")

    db = SessionLocal()
    opp = db.get(Opportunity, opp_id)
    assert opp.stage == OpportunityStage.SAMPLE_SENT
    db.close()


def test_dashboard_creates_stuck_task(client):
    db = SessionLocal()
    company = _company(db)
    stuck = _opp(db, company, "首页卡住询盘", OpportunityStage.INQUIRY, 15)
    stuck_id = stuck.id
    db.close()

    resp = client.get("/dashboard")
    assert resp.status_code == 200

    db = SessionLocal()
    tasks = (
        db.query(Task)
        .filter(Task.related_type == "opportunity", Task.related_id == stuck_id)
        .all()
    )
    assert len(tasks) == 1
    assert tasks[0].status == TaskStatus.OPEN
    db.close()


def test_workflow_stuck_task_dedupes_and_retires():
    """The daily workflow and the dashboard hook share one rule:
    a workflow-created stuck task blocks a duplicate, and retires
    when the deal closes."""
    from app.services import workflows as workflow_service
    from app.services.pipeline import STALE_TASK_MARKER

    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company, "工作流卡住询盘", OpportunityStage.INQUIRY, 20)

    # Workflow creates the task (marker in notes, workflow title).
    assert workflow_service.run_stale_opportunity(db) == 1
    # Dashboard hook must not create a second one.
    assert ensure_stuck_followup_tasks(db) == {"created": 0, "completed": 0}
    tasks = db.query(Task).filter(Task.related_id == opp.id).all()
    assert len(tasks) == 1
    assert STALE_TASK_MARKER in tasks[0].notes

    # Deal closes: the workflow task retires on the next pass.
    opp.stage = OpportunityStage.LOST
    db.commit()
    assert ensure_stuck_followup_tasks(db) == {"created": 0, "completed": 1}
    db.refresh(tasks[0])
    assert tasks[0].status == TaskStatus.DONE
    db.close()


def test_ensure_task_carries_workflow_marker():
    """A task created by the dashboard hook is visible to the
    workflow's marker dedupe, so the daily run adds nothing."""
    from app.services import workflows as workflow_service
    from app.services.pipeline import STALE_TASK_MARKER

    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company, "首页卡住询盘2", OpportunityStage.INQUIRY, 20)

    assert ensure_stuck_followup_tasks(db) == {"created": 1, "completed": 0}
    task = db.query(Task).filter(Task.related_id == opp.id).first()
    assert STALE_TASK_MARKER in task.notes
    assert workflow_service.run_stale_opportunity(db) == 0
    db.close()


def test_orphan_tasks_retire_when_record_deleted():
    """Follow-ups for deleted quotes/opportunities complete
    themselves instead of lingering forever."""
    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company, "将被删的询盘", OpportunityStage.INQUIRY, 0)
    quote = create_quote_for_opportunity(db, opp)
    db.add(Task(title="跟进报价 Q-x", status=TaskStatus.OPEN,
                related_type="quote", related_id=quote.id))
    db.add(Task(title="手工跟进", status=TaskStatus.OPEN,
                related_type="opportunity", related_id=opp.id))
    db.commit()

    db.delete(quote)
    db.delete(opp)
    db.commit()

    result = ensure_stuck_followup_tasks(db)
    assert result["completed"] == 2
    remaining = db.query(Task).filter(Task.status == TaskStatus.OPEN).all()
    assert remaining == []
    db.close()


def test_deleted_stuck_opp_task_counted_once():
    """A stuck-task whose opportunity is deleted matches both the
    retire rule and the orphan sweep; it must complete exactly once
    in the reported count (sessions run with autoflush off)."""
    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company, "卡住后被删", OpportunityStage.INQUIRY, 20)
    assert ensure_stuck_followup_tasks(db) == {"created": 1, "completed": 0}
    db.delete(opp)
    db.commit()
    assert ensure_stuck_followup_tasks(db) == {"created": 0, "completed": 1}
    db.close()
