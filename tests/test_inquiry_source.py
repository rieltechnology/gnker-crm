"""Inquiry auto-task + opportunity source channel + channel funnel."""

from datetime import date

from app.database import SessionLocal
from app.models import ApiToken, Company, Opportunity, Task, User
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus
from app.routers.reports import _funnel_data
from app.services.api_tokens import hash_token

RAW_TOKEN = "test-inquiry-token"


def _seed_token(db):
    user = User(email="owner@test.local", password_hash="x", display_name="Owner")
    db.add(user)
    db.commit()
    db.refresh(user)
    db.add(
        ApiToken(user_id=user.id, name="test", token_hash=hash_token(RAW_TOKEN))
    )
    db.commit()


def test_website_inquiry_creates_reply_task_and_source(client):
    db = SessionLocal()
    _seed_token(db)
    db.close()

    resp = client.post(
        "/api/inquiries",
        json={
            "name": "Daniel Buyer",
            "company": "Acme Trading",
            "email": "daniel@acme.test",
            "country": "USA",
            "category": "Presentation remotes",
            "message": "Please quote 500 units of K500.",
        },
        headers={
            "X-Api-Token": RAW_TOKEN,
            "Origin": "https://www.gnker.com",
        },
    )
    assert resp.status_code == 201, resp.text
    opp_id = resp.json()["opportunityId"]

    db = SessionLocal()
    opp = db.get(Opportunity, opp_id)
    assert opp.source == "网站询盘"
    tasks = (
        db.query(Task)
        .filter(
            Task.related_type == "opportunity",
            Task.related_id == opp_id,
            Task.status == TaskStatus.OPEN,
        )
        .all()
    )
    assert len(tasks) == 1
    assert tasks[0].title == "回复网站询盘：Acme Trading"
    assert tasks[0].due_date == date.today()
    assert "daniel@acme.test" in tasks[0].notes
    db.close()


def test_funnel_by_source():
    db = SessionLocal()
    company = Company(name="Acme Trading")
    db.add(company)
    db.commit()
    db.refresh(company)
    for source, stage in [
        ("TradeKey", OpportunityStage.WON),
        ("TradeKey", OpportunityStage.LOST),
        ("TradeKey", OpportunityStage.INQUIRY),
        ("网站询盘", OpportunityStage.QUOTE_SENT),
        ("", OpportunityStage.INQUIRY),
    ]:
        db.add(
            Opportunity(
                company_id=company.id, title="deal", stage=stage, source=source
            )
        )
    db.commit()

    by_source = {r["source"]: r for r in _funnel_data(db)["by_source"]}
    assert by_source["TradeKey"]["total"] == 3
    assert by_source["TradeKey"]["won"] == 1
    assert by_source["TradeKey"]["lost"] == 1
    assert by_source["TradeKey"]["open"] == 1
    assert by_source["TradeKey"]["win_rate"] == 50.0
    assert by_source["网站询盘"]["open"] == 1
    assert by_source["网站询盘"]["win_rate"] is None
    assert by_source["未标注"]["total"] == 1
    db.close()


def test_opportunity_source_roundtrip_via_api(client):
    db = SessionLocal()
    company = Company(name="Acme Trading")
    db.add(company)
    db.commit()
    db.refresh(company)
    company_id = company.id
    db.close()

    resp = client.post(
        "/api/opportunities",
        json={"company_id": company_id, "title": "K500 deal", "source": "展会"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["source"] == "展会"
    opp_id = resp.json()["id"]

    resp = client.put(f"/api/opportunities/{opp_id}", json={"source": "转介绍"})
    assert resp.json()["source"] == "转介绍"
