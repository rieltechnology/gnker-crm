"""Workbench extreme pack: today centre, scoring, tags, duplicates,
cadence task generation, insights."""

from datetime import date, datetime, timedelta

from app.database import SessionLocal
from app.models import Company, Opportunity, Person, Quote, Sample, Task
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus
from app.services import workbench


def _seed():
    db = SessionLocal()
    acme = Company(
        name="Acme GmbH", website="https://www.acme.example",
        country="Germany", type="distributor", source="website",
    )
    dupe = Company(name="Acme GmbH", website="acme.example")
    bare = Company(name="Bare Co")
    db.add_all([acme, dupe, bare])
    db.commit()
    db.add(Person(
        company_id=acme.id, name="Anna Buyer",
        email="anna@acme.example", title="Purchasing Manager",
    ))
    db.add(Person(
        company_id=dupe.id, name="Anna B.",
        email="anna@acme.example",
    ))
    opp = Opportunity(
        company_id=acme.id, title="K500 OEM deal",
        stage=OpportunityStage.QUOTE_SENT,
        created_at=datetime.utcnow() - timedelta(days=20),
        updated_at=datetime.utcnow() - timedelta(days=10),
    )
    db.add(opp)
    db.commit()
    db.add(Quote(
        opportunity_id=opp.id, quote_number="Q-TEST-1",
        valid_until=date.today() + timedelta(days=2),
    ))
    db.add(Sample(
        opportunity_id=opp.id, product_name="K500",
        delivered_date=date.today() - timedelta(days=5), feedback="",
    ))
    db.add(Task(
        title="overdue", status=TaskStatus.OPEN,
        due_date=date.today() - timedelta(days=1),
    ))
    db.commit()
    ids = (acme.id, dupe.id, bare.id, opp.id)
    db.close()
    return ids


def test_today_page_and_overview(client):
    _seed()
    resp = client.get("/today")
    assert resp.status_code == 200
    assert "今日行动中心" in resp.text
    assert "K500 OEM deal" in resp.text
    db = SessionLocal()
    overview = workbench.today_overview(db)
    assert len(overview["overdue_tasks"]) == 1
    assert len(overview["rotting"]) == 1
    assert len(overview["expiring_quotes"]) == 1
    assert len(overview["sample_followups"]) == 1
    db.close()


def test_scoring_ranking_and_tags(client):
    acme_id, _, bare_id, _ = _seed()
    db = SessionLocal()
    rows = workbench.ranked_companies(db)
    assert rows[0]["company"].id == acme_id
    assert rows[0]["score"] > rows[-1]["score"]
    assert rows[0]["reasons"]
    workbench.set_company_tags(db, acme_id, ["重点", "德国", "重点"])
    assert workbench.get_tags(db)[str(acme_id)] == ["重点", "德国"]
    db.close()
    resp = client.get("/workbench/scores?tag=重点")
    assert resp.status_code == 200
    assert "Acme GmbH" in resp.text
    resp = client.post(
        f"/workbench/companies/{bare_id}/tags",
        data={"tags": "新客户， 待开发"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    db = SessionLocal()
    assert workbench.get_tags(db)[str(bare_id)] == ["新客户", "待开发"]
    db.close()


def test_duplicates_read_only(client):
    _seed()
    db = SessionLocal()
    dup = workbench.find_duplicates(db)
    assert len(dup["same_domain"]) == 1
    assert len(dup["same_name"]) == 1
    assert len(dup["same_email"]) == 1
    assert db.query(Company).count() == 3  # nothing merged/deleted
    db.close()
    resp = client.get("/workbench/duplicates")
    assert resp.status_code == 200
    assert "acme.example" in resp.text


def test_cadence_tasks_idempotent(client):
    _seed()
    resp = client.post("/today/cadence", follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    first = (
        db.query(Task)
        .filter(Task.notes.contains(workbench.CADENCE_MARKER))
        .count()
    )
    assert first == 3  # rotting opp + expiring quote + sample feedback
    result = workbench.generate_cadence_tasks(db)
    assert result["created"] == 0
    db.close()


def test_insights_page(client):
    _seed()
    resp = client.get("/workbench/insights")
    assert resp.status_code == 200
    assert "经营洞察" in resp.text
    assert "Germany" in resp.text
    db = SessionLocal()
    data = workbench.insights(db)
    assert data["company_total"] == 3
    assert data["rotting_total"] == 1
    db.close()
