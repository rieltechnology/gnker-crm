"""Dashboard MoM pills and the open-pipeline hero amount.

All numbers come from real created_at values: records created this month
vs last month. A missing baseline must yield None (the page shows "—").
"""

from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import Company, Opportunity
from app.models.opportunity import OpportunityStage


def _this_month():
    now = datetime.utcnow()
    return datetime(now.year, now.month, 5, 10, 0, 0)


def _last_month():
    now = datetime.utcnow()
    if now.month > 1:
        return datetime(now.year, now.month - 1, 5, 10, 0, 0)
    return datetime(now.year - 1, 12, 5, 10, 0, 0)


def test_mom_and_open_amount(client):
    db = SessionLocal()
    company = Company(name="Acme Trading", website="https://www.acme.test")
    db.add(company)
    db.commit()
    db.refresh(company)

    def opp(title, stage, amount, created_at):
        row = Opportunity(
            company_id=company.id,
            title=title,
            stage=stage,
            amount=amount,
            currency="USD",
            created_at=created_at,
        )
        db.add(row)
        return row

    this_month = _this_month()
    last_month = _last_month()
    # Two open opportunities this month (USD 1000 + 2000), one last month.
    opp("本月询盘 A", OpportunityStage.INQUIRY, 1000, this_month)
    opp("本月询盘 B", OpportunityStage.NEGOTIATION, 2000, this_month)
    opp("上月询盘", OpportunityStage.INQUIRY, 1000, last_month)
    # Won this month: counts for the stage total, not the open amount.
    opp("已成交", OpportunityStage.WON, 5000, this_month)
    db.commit()
    db.close()

    data = client.get("/api/dashboard/summary").json()
    kpis = data["kpis"]
    assert kpis["opportunities"] == 3
    # Open total: USD 1000 + 2000 this month + USD 1000 last month.
    assert kpis["open_amount"] == {"currency": "USD", "value": 4000.0, "other": {}}
    # Opportunities: 3 created this month vs 1 last month -> +200%.
    assert kpis["mom"]["opportunities"] == 200
    # Open amount: USD 3000 new this month vs USD 1000 last month -> +200%.
    assert kpis["mom"]["open_amount"] == 200
    # No company was created last month, so the baseline is missing -> None.
    assert kpis["mom"]["companies"] is None
    # No quotes/samples at all -> None, not a fabricated 0%.
    assert kpis["mom"]["quotes"] is None
    assert kpis["mom"]["samples"] is None
