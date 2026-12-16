"""Workflow tests — the two rebuilt Twenty rules plus the /workflows page.

Stale-opportunity reminder (daily): an open opportunity untouched for
7+ days gets a follow-up task; won/lost/recent ones do not; a second run
creates nothing new. Quote/sample follow-up (hourly): a quote created or
a sample shipped in the last 7 days gets a task due 3 days after the
event; older records and unshipped samples do not.
"""

from datetime import date, datetime, timedelta

import pytest

from app.database import SessionLocal
from app.models import Company, Opportunity, Quote, Sample, Task, Workflow
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus
from app.services import workflows as workflow_service


@pytest.fixture()
def db():
    session = SessionLocal()
    yield session
    session.close()


def _company(db, name="Acme"):
    c = Company(name=name, website="", country="", type="", source="", notes="")
    db.add(c)
    db.flush()
    return c


def _opportunity(db, company, title="Opp", stage=OpportunityStage.INQUIRY,
                 updated_days_ago=0):
    now = datetime.utcnow()
    opp = Opportunity(
        company_id=company.id,
        title=title,
        stage=stage,
        amount=None,
        currency="USD",
        created_at=now - timedelta(days=updated_days_ago),
        updated_at=now - timedelta(days=updated_days_ago),
    )
    db.add(opp)
    db.flush()
    return opp


def _quote(db, opp, number="Q-1"):
    q = Quote(
        opportunity_id=opp.id,
        quote_number=number,
        amount=100.0,
        currency="USD",
        created_at=datetime.utcnow(),
    )
    db.add(q)
    db.flush()
    return q


def _sample(db, opp, shipped_days_ago=None):
    s = Sample(
        opportunity_id=opp.id,
        product_name="K400",
        quantity=1,
        shipped_date=(
            date.today() - timedelta(days=shipped_days_ago)
            if shipped_days_ago is not None
            else None
        ),
    )
    db.add(s)
    db.flush()
    return s


def _open_tasks(db, marker):
    return (
        db.query(Task)
        .filter(Task.status == TaskStatus.OPEN)
        .filter(Task.notes.like(f"%{marker}%"))
        .all()
    )


# ---- stale-opportunity rule ------------------------------------------


def test_stale_opportunity_creates_task(db):
    c = _company(db)
    opp = _opportunity(db, c, updated_days_ago=8)
    workflow_service.ensure_workflows(db)
    # The workflow runs on naive UTC (the app-wide convention); pin the
    # same instant for the run and the expectation, otherwise the test
    # flakes when the UTC date and the local date differ (00:00-08:00 CST).
    now = datetime.utcnow()
    created = workflow_service.run_stale_opportunity(db, now=now)
    assert created == 1
    tasks = _open_tasks(db, workflow_service.STALE_MARKER)
    assert len(tasks) == 1
    assert tasks[0].related_type == "opportunity"
    assert tasks[0].related_id == opp.id
    assert tasks[0].due_date == now.date()
    assert opp.title in tasks[0].title


def test_stale_opportunity_skips_recent_won_and_lost(db):
    c = _company(db)
    _opportunity(db, c, "recent", updated_days_ago=3)
    _opportunity(db, c, "won", stage=OpportunityStage.WON, updated_days_ago=30)
    _opportunity(db, c, "lost", stage=OpportunityStage.LOST, updated_days_ago=30)
    workflow_service.ensure_workflows(db)
    assert workflow_service.run_stale_opportunity(db) == 0
    assert _open_tasks(db, workflow_service.STALE_MARKER) == []


def test_stale_opportunity_dedupes(db):
    c = _company(db)
    _opportunity(db, c, updated_days_ago=10)
    workflow_service.ensure_workflows(db)
    assert workflow_service.run_stale_opportunity(db) == 1
    assert workflow_service.run_stale_opportunity(db) == 0
    assert len(_open_tasks(db, workflow_service.STALE_MARKER)) == 1


def test_stale_opportunity_after_task_done_creates_again(db):
    c = _company(db)
    _opportunity(db, c, updated_days_ago=10)
    workflow_service.ensure_workflows(db)
    assert workflow_service.run_stale_opportunity(db) == 1
    task = _open_tasks(db, workflow_service.STALE_MARKER)[0]
    task.status = TaskStatus.DONE
    db.commit()
    assert workflow_service.run_stale_opportunity(db) == 1


# ---- quote/sample follow-up rule --------------------------------------


def test_quote_creates_followup_due_in_3_days(db):
    c = _company(db)
    opp = _opportunity(db, c)
    q = _quote(db, opp, "Q-2026-001")
    workflow_service.ensure_workflows(db)
    assert workflow_service.run_quote_sample_followup(db) == 1
    tasks = _open_tasks(db, workflow_service.FOLLOWUP_MARKER)
    assert len(tasks) == 1
    assert tasks[0].title == "跟进报价 Q-2026-001"
    assert tasks[0].due_date == q.created_at.date() + timedelta(days=3)
    assert tasks[0].related_type == "quote"
    assert tasks[0].related_id == q.id


def test_old_quote_gets_no_followup(db):
    c = _company(db)
    opp = _opportunity(db, c)
    q = _quote(db, opp)
    q.created_at = datetime.utcnow() - timedelta(days=30)
    db.commit()
    workflow_service.ensure_workflows(db)
    assert workflow_service.run_quote_sample_followup(db) == 0


def test_sample_shipped_creates_followup_unshipped_does_not(db):
    c = _company(db)
    opp = _opportunity(db, c)
    shipped = _sample(db, opp, shipped_days_ago=1)
    _sample(db, opp, shipped_days_ago=None)
    workflow_service.ensure_workflows(db)
    assert workflow_service.run_quote_sample_followup(db) == 1
    tasks = _open_tasks(db, workflow_service.FOLLOWUP_MARKER)
    assert tasks[0].title == "跟进样品 K400"
    assert tasks[0].due_date == shipped.shipped_date + timedelta(days=3)
    assert tasks[0].related_type == "sample"


def test_quote_sample_followup_dedupes(db):
    c = _company(db)
    opp = _opportunity(db, c)
    _quote(db, opp)
    workflow_service.ensure_workflows(db)
    assert workflow_service.run_quote_sample_followup(db) == 1
    assert workflow_service.run_quote_sample_followup(db) == 0


# ---- dispatcher, toggle, run log --------------------------------------


def test_run_workflows_respects_interval_and_enabled(db):
    workflow_service.ensure_workflows(db)
    ran = workflow_service.run_workflows(db)
    assert {w.key for w, _ in ran} == {
        "stale-opportunity-7d",
        "quote-sample-followup",
        "quote-expiry",
        "sample-feedback",
    }
    # Second call immediately: all intervals (24h / 1h) block re-runs.
    assert workflow_service.run_workflows(db) == []
    # Disabling one workflow removes it from the dispatcher.
    stale = db.query(Workflow).filter(
        Workflow.key == "stale-opportunity-7d"
    ).one()
    stale.enabled = False
    stale.last_run_at = None
    followup = db.query(Workflow).filter(
        Workflow.key == "quote-sample-followup"
    ).one()
    followup.last_run_at = None
    db.commit()
    ran = workflow_service.run_workflows(db)
    assert [w.key for w, _ in ran] == ["quote-sample-followup"]


def test_run_workflow_writes_run_log(db):
    c = _company(db)
    _opportunity(db, c, updated_days_ago=9)
    workflow_service.ensure_workflows(db)
    stale = db.query(Workflow).filter(
        Workflow.key == "stale-opportunity-7d"
    ).one()
    created = workflow_service.run_workflow(db, stale)
    assert created == 1
    db.refresh(stale)
    assert stale.last_run_at is not None
    assert len(stale.runs) == 1
    assert stale.runs[0].status == "ok"
    assert stale.runs[0].tasks_created == 1


def test_run_workflow_disabled_creates_nothing(db):
    workflow_service.ensure_workflows(db)
    stale = db.query(Workflow).filter(
        Workflow.key == "stale-opportunity-7d"
    ).one()
    stale.enabled = False
    db.commit()
    assert workflow_service.run_workflow(db, stale) == 0


# ---- HTTP: /workflows page, toggle, run-now ----------------------------


def test_workflows_page_renders(client):
    r = client.get("/workflows")
    assert r.status_code == 200
    assert "7天未更新商机跟进提醒" in r.text
    assert "报价/样品已发自动跟进任务" in r.text


def test_workflows_toggle_and_run_now(client, db):
    workflow_service.ensure_workflows(db)
    db.close()
    r = client.post(
        "/workflows/stale-opportunity-7d/toggle", follow_redirects=False
    )
    assert r.status_code == 303
    db2 = SessionLocal()
    stale = db2.query(Workflow).filter(
        Workflow.key == "stale-opportunity-7d"
    ).one()
    assert stale.enabled is False
    db2.close()
    # Run-now on a disabled workflow does nothing and still redirects.
    r = client.post("/workflows/stale-opportunity-7d/run", follow_redirects=False)
    assert r.status_code == 303


def test_workflows_run_now_creates_task(client, db):
    c = _company(db)
    _opportunity(db, c, updated_days_ago=9)
    workflow_service.ensure_workflows(db)
    db.close()
    r = client.post(
        "/workflows/stale-opportunity-7d/run", follow_redirects=False
    )
    assert r.status_code == 303
    db2 = SessionLocal()
    assert len(_open_tasks(db2, workflow_service.STALE_MARKER)) == 1
    db2.close()


# ---- dashboard KPI -----------------------------------------------------


def test_dashboard_summary_includes_stale_count(client, db):
    c = _company(db)
    _opportunity(db, c, "old", updated_days_ago=8)
    _opportunity(db, c, "new", updated_days_ago=1)
    db.commit()
    db.close()
    r = client.get("/api/dashboard/summary")
    assert r.status_code == 200
    assert r.json()["kpis"]["stale_opportunities"] == 1
