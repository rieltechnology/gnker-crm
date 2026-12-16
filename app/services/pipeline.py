"""Pipeline overview data for the dashboard home.

The CRM is organized as one B2B pipeline:

    获客 → 触达 → 询盘 → 报价 → 样品 → 成交

This module counts what is sitting at each stage right now, and
which open opportunities have been stuck (no update for 7+ days),
so the home page shows the whole line — and its blockages — at a
glance. Read-only. Stage definitions stay in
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
    stages = [
        {
            "key": "leads",
            "label": "获客",
            "count": db.query(func.count(AcquisitionLead.id)).scalar() or 0,
            "sub": "线索 · 找客户/开发信",
            "href": "/acquisition",
            "alert": "",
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
    return {"stages": stages, "stuck": stuck, "stuck_total": stuck_total}
