"""Pipeline overview: stage counts, stuck detection, nav grouping.

The dashboard home is the pipeline overview （获客 → 触达 → 询盘 →
报价 → 样品 → 成交）; the sidebar nav is grouped in the same order.
"""

from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import AcquisitionLead, Company, Opportunity
from app.models.opportunity import OpportunityStage
from app.services.pipeline import pipeline_overview


def _seed(db):
    company = Company(name="Acme Trading", website="https://www.acme.test")
    db.add(company)
    db.commit()
    db.refresh(company)

    def opp(title, stage, updated_days_ago):
        row = Opportunity(
            company_id=company.id,
            title=title,
            stage=stage,
            amount=1000,
            currency="USD",
            updated_at=datetime.utcnow() - timedelta(days=updated_days_ago),
        )
        db.add(row)
        return row

    opp("新询盘", OpportunityStage.INQUIRY, 1)
    opp("卡住的询盘", OpportunityStage.INQUIRY, 20)
    opp("已确认待报价", OpportunityStage.CONFIRMED, 2)
    opp("报价中", OpportunityStage.QUOTE_SENT, 3)
    opp("已成交", OpportunityStage.WON, 30)
    opp("已丢单", OpportunityStage.LOST, 30)
    db.add(
        AcquisitionLead(
            company_name="Prospect Co",
            contact_email="buyer@prospect.test",
        )
    )
    db.commit()


def test_pipeline_counts_and_stuck():
    db = SessionLocal()
    _seed(db)
    data = pipeline_overview(db, mail_unread=7, replies_unread=2)
    db.close()

    stages = {s["key"]: s for s in data["stages"]}
    assert [s["key"] for s in data["stages"]] == [
        "leads",
        "outreach",
        "inquiry",
        "quote",
        "sample",
        "won",
    ]
    assert stages["leads"]["count"] == 1
    assert stages["outreach"]["count"] == 7
    assert "回信 2" in stages["outreach"]["sub"]
    # 询盘 stage = INQUIRY + CONFIRMED.
    assert stages["inquiry"]["count"] == 3
    assert stages["quote"]["count"] == 1
    assert stages["won"]["count"] == 1
    # Only the 20-day-old open opportunity is stuck; WON/LOST never count.
    assert data["stuck_total"] == 1
    assert data["stuck"][0]["title"] == "卡住的询盘"
    assert data["stuck"][0]["days"] >= 20
    assert "停留 >7 天" in stages["inquiry"]["alert"]


def test_dashboard_shows_pipeline_and_grouped_nav(client):
    db = SessionLocal()
    _seed(db)
    db.close()

    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert "业务流水线" in resp.text
    assert "卡住的商机" in resp.text
    assert "卡住的询盘" in resp.text
    # Sidebar groups follow the pipeline order.
    for label in ("流水线总览", "① 获客", "触达 · 客户消息", "③ 询盘与跟进", "④ 报价与成交", "⑤ 产品库"):
        assert label in resp.text, label
    # Every module is still reachable from the nav.
    for href in ("/sourcing-center", "/mail/replies", "/opportunities/board", "/quotes", "/products", "/settings/fees"):
        assert f'href="{href}"' in resp.text, href
