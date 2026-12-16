"""Quote-expiry and sample-feedback reminder rules.

Quote expiry (daily): a quote expiring within 3 days (or lapsed
within 7) on an open deal gets a chase task; extending validity or
closing the deal retires it. Sample feedback (daily): a sample
shipped 10+ days ago with no feedback gets a chase task; recording
feedback retires it.
"""

from datetime import date, datetime, timedelta

from app.database import SessionLocal
from app.models import Company, Opportunity, Quote, Sample, Task
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus
from app.services import workflows as workflow_service


def _company(db):
    company = Company(name="Acme Trading", website="https://www.acme.test")
    db.add(company)
    db.commit()
    db.refresh(company)
    return company


def _opp(db, company, stage=OpportunityStage.QUOTE_SENT):
    opp = Opportunity(company_id=company.id, title="K500 询盘", stage=stage)
    db.add(opp)
    db.commit()
    db.refresh(opp)
    return opp


def _quote(db, opp, number, valid_until):
    quote = Quote(
        opportunity_id=opp.id if opp else None,
        quote_number=number,
        amount=100.0,
        currency="USD",
        valid_until=valid_until,
    )
    db.add(quote)
    db.commit()
    db.refresh(quote)
    return quote


def _sample(db, opp, shipped_days_ago, feedback=""):
    sample = Sample(
        opportunity_id=opp.id,
        product_name="K500",
        quantity=1,
        shipped_date=date.today() - timedelta(days=shipped_days_ago),
        feedback=feedback,
    )
    db.add(sample)
    db.commit()
    db.refresh(sample)
    return sample


def _open_marker_tasks(db, marker):
    return (
        db.query(Task)
        .filter(Task.status == TaskStatus.OPEN, Task.notes.like(f"%{marker}%"))
        .all()
    )


def test_quote_expiry_creates_task_inside_window():
    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company)
    soon = _quote(db, opp, "Q-EXP-1", date.today() + timedelta(days=2))
    _quote(db, opp, "Q-EXP-2", date.today() + timedelta(days=30))

    assert workflow_service.run_quote_expiry(db) == 1
    tasks = _open_marker_tasks(db, workflow_service.EXPIRY_MARKER)
    assert len(tasks) == 1
    assert tasks[0].related_id == soon.id
    assert "即将到期" in tasks[0].title
    assert tasks[0].due_date == date.today()

    # Dedupes on a second pass.
    assert workflow_service.run_quote_expiry(db) == 0
    db.close()


def test_quote_expiry_recently_expired_and_retirement():
    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company)
    lapsed = _quote(db, opp, "Q-EXP-3", date.today() - timedelta(days=2))

    assert workflow_service.run_quote_expiry(db) == 1
    task = _open_marker_tasks(db, workflow_service.EXPIRY_MARKER)[0]
    assert "已过期" in task.title

    # Extending validity retires the chase task.
    lapsed.valid_until = date.today() + timedelta(days=30)
    db.commit()
    assert workflow_service.run_quote_expiry(db) == 0
    db.refresh(task)
    assert task.status == TaskStatus.DONE
    db.close()


def test_quote_expiry_skips_closed_deals():
    db = SessionLocal()
    company = _company(db)
    won = _opp(db, company, stage=OpportunityStage.WON)
    _quote(db, won, "Q-EXP-4", date.today() + timedelta(days=1))
    assert workflow_service.run_quote_expiry(db) == 0
    assert _open_marker_tasks(db, workflow_service.EXPIRY_MARKER) == []
    db.close()


def test_sample_feedback_creates_task_after_10_days():
    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company, stage=OpportunityStage.SAMPLE_SENT)
    stale = _sample(db, opp, shipped_days_ago=15)
    _sample(db, opp, shipped_days_ago=3)

    assert workflow_service.run_sample_feedback(db) == 1
    tasks = _open_marker_tasks(db, workflow_service.FEEDBACK_MARKER)
    assert len(tasks) == 1
    assert tasks[0].related_id == stale.id
    assert "追踪样品反馈" in tasks[0].title

    assert workflow_service.run_sample_feedback(db) == 0
    db.close()


def test_sample_feedback_retires_when_feedback_recorded():
    db = SessionLocal()
    company = _company(db)
    opp = _opp(db, company, stage=OpportunityStage.SAMPLE_SENT)
    sample = _sample(db, opp, shipped_days_ago=20)

    assert workflow_service.run_sample_feedback(db) == 1
    task = _open_marker_tasks(db, workflow_service.FEEDBACK_MARKER)[0]

    sample.feedback = "客户测试通过，准备下单"
    db.commit()
    assert workflow_service.run_sample_feedback(db) == 0
    db.refresh(task)
    assert task.status == TaskStatus.DONE
    db.close()


def test_new_workflows_seeded_and_dispatchable():
    db = SessionLocal()
    workflow_service.ensure_workflows(db)
    keys = {w.key for w in workflow_service.ensure_workflows(db)}
    assert {"quote-expiry", "sample-feedback"} <= keys
    now = datetime.utcnow()
    ran = dict(
        (w.key, created) for w, created in workflow_service.run_workflows(db, now=now)
    )
    assert "quote-expiry" in ran and "sample-feedback" in ran
    db.close()
