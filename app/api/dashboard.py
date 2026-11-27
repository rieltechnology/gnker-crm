"""Dashboard statistics API.

Returns the KPI structure the workbench page renders. When the database is
empty (fresh install) every count is 0 and the lists are empty — the page
renders an honest empty state instead of failing. If the database cannot be
reached at all, the endpoint still answers with zeros so the page loads.
"""

from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Document, Opportunity, Quote, Sample

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


def _count(db: Session, model) -> int:
    try:
        return db.query(func.count(model.id)).scalar() or 0
    except Exception:
        return 0


@router.get("/summary")
def summary(db: Session = Depends(get_db)):
    companies = _count(db, Company)
    opportunities = _count(db, Opportunity)
    quotes = _count(db, Quote)
    samples = _count(db, Sample)
    documents = _count(db, Document)

    by_stage = {}
    try:
        rows = (
            db.query(Opportunity.stage, func.count(Opportunity.id))
            .group_by(Opportunity.stage)
            .all()
        )
        by_stage = {str(stage.value): n for stage, n in rows}
    except Exception:
        by_stage = {}

    recent = []
    try:
        for opp in (
            db.query(Opportunity).order_by(Opportunity.id.desc()).limit(8).all()
        ):
            recent.append(
                {
                    "id": opp.id,
                    "title": opp.title,
                    "stage": opp.stage.value,
                    "amount": float(opp.amount) if opp.amount is not None else None,
                    "currency": opp.currency,
                }
            )
    except Exception:
        recent = []

    return {
        "kpis": {
            "companies": companies,
            "opportunities": opportunities,
            "quotes": quotes,
            "samples": samples,
            "documents": documents,
        },
        "pipeline_by_stage": by_stage,
        "recent_opportunities": recent,
    }
