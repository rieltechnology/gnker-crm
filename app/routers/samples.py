"""Samples — list, create, edit, delete (pages + JSON API)."""

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Opportunity, Sample
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query, parse_date, parse_decimal, parse_int

router = APIRouter(tags=["samples"])


def _serialize(s: Sample) -> dict:
    return {
        "id": s.id,
        "opportunity_id": s.opportunity_id,
        "product_name": s.product_name,
        "quantity": s.quantity,
        "fee": float(s.fee) if s.fee is not None else None,
        "currency": s.currency,
        "tracking_number": s.tracking_number,
        "shipped_date": s.shipped_date.isoformat() if s.shipped_date else None,
        "delivered_date": s.delivered_date.isoformat() if s.delivered_date else None,
        "feedback": s.feedback,
        "created_at": s.created_at.isoformat() if s.created_at else None,
    }


def _apply_filters(db: Session, q: str | None, opportunity_id: int | None):
    query = db.query(Sample)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Sample.product_name.ilike(like))
            | (Sample.tracking_number.ilike(like))
        )
    if opportunity_id:
        query = query.filter(Sample.opportunity_id == opportunity_id)
    return query.order_by(Sample.id.desc())


def _opp_map(db: Session):
    opps = db.query(Opportunity).order_by(Opportunity.id.desc()).all()
    companies = {c.id: c.name for c in db.query(Company).all()}
    return opps, companies


# ---- Pages ----

@router.get("/samples")
def list_page(
    request: Request,
    q: str | None = None,
    opportunity_id: int | None = None,
    db: Session = Depends(get_db),
):
    pagination = paginate_query(_apply_filters(db, q, opportunity_id), request)
    samples = pagination.items
    opps, companies = _opp_map(db)
    opp_map = {o.id: o for o in opps}
    return templates.TemplateResponse(
        request,
        "samples/list.html",
        page_ctx(
            request,
            "samples",
            samples=samples,
            pagination=pagination,
            opportunities=opps,
            opp_map=opp_map,
            companies=companies,
            q=q or "",
            opportunity_id=opportunity_id or "",
        ),
    )


@router.get("/samples/new")
def new_page(
    request: Request,
    opportunity_id: int | None = None,
    db: Session = Depends(get_db),
):
    opps, companies = _opp_map(db)
    return templates.TemplateResponse(
        request,
        "samples/form.html",
        page_ctx(
            request,
            "samples",
            sample=None,
            opportunities=opps,
            companies=companies,
            preselect_opportunity=opportunity_id or "",
        ),
    )


@router.post("/samples/new")
def create_page(
    opportunity_id: int = Form(...),
    product_name: str = Form(...),
    quantity: str = Form("1"),
    fee: str = Form(""),
    currency: str = Form("USD"),
    tracking_number: str = Form(""),
    shipped_date: str = Form(""),
    delivered_date: str = Form(""),
    feedback: str = Form(""),
    db: Session = Depends(get_db),
):
    sample = Sample(
        opportunity_id=opportunity_id,
        product_name=product_name.strip(),
        quantity=parse_int(quantity, 1) or 1,
        fee=parse_decimal(fee),
        currency=(currency or "USD").strip().upper()[:3],
        tracking_number=tracking_number.strip(),
        shipped_date=parse_date(shipped_date),
        delivered_date=parse_date(delivered_date),
        feedback=feedback.strip(),
    )
    db.add(sample)
    db.commit()
    return RedirectResponse(url="/samples", status_code=303)


@router.get("/samples/{sample_id}")
def detail_page(request: Request, sample_id: int, db: Session = Depends(get_db)):
    sample = db.get(Sample, sample_id)
    if sample is None:
        return RedirectResponse(url="/samples", status_code=303)
    opp = db.get(Opportunity, sample.opportunity_id)
    company_name = ""
    if opp is not None:
        company = db.get(Company, opp.company_id)
        company_name = company.name if company else ""
    return templates.TemplateResponse(
        request,
        "samples/detail.html",
        page_ctx(
            request,
            "samples",
            sample=sample,
            opportunity=opp,
            company_name=company_name,
        ),
    )


@router.get("/samples/{sample_id}/edit")
def edit_page(request: Request, sample_id: int, db: Session = Depends(get_db)):
    sample = db.get(Sample, sample_id)
    if sample is None:
        return RedirectResponse(url="/samples", status_code=303)
    opps, companies = _opp_map(db)
    return templates.TemplateResponse(
        request,
        "samples/form.html",
        page_ctx(
            request,
            "samples",
            sample=sample,
            opportunities=opps,
            companies=companies,
            preselect_opportunity=sample.opportunity_id,
        ),
    )


@router.post("/samples/{sample_id}/edit")
def update_page(
    sample_id: int,
    opportunity_id: int = Form(...),
    product_name: str = Form(...),
    quantity: str = Form("1"),
    fee: str = Form(""),
    currency: str = Form("USD"),
    tracking_number: str = Form(""),
    shipped_date: str = Form(""),
    delivered_date: str = Form(""),
    feedback: str = Form(""),
    db: Session = Depends(get_db),
):
    sample = db.get(Sample, sample_id)
    if sample is None:
        return RedirectResponse(url="/samples", status_code=303)
    sample.opportunity_id = opportunity_id
    sample.product_name = product_name.strip()
    sample.quantity = parse_int(quantity, 1) or 1
    sample.fee = parse_decimal(fee)
    sample.currency = (currency or "USD").strip().upper()[:3]
    sample.tracking_number = tracking_number.strip()
    sample.shipped_date = parse_date(shipped_date)
    sample.delivered_date = parse_date(delivered_date)
    sample.feedback = feedback.strip()
    db.commit()
    return RedirectResponse(url="/samples", status_code=303)


@router.post("/samples/{sample_id}/delete")
def delete_page(sample_id: int, db: Session = Depends(get_db)):
    sample = db.get(Sample, sample_id)
    if sample is not None:
        db.delete(sample)
        db.commit()
    return RedirectResponse(url="/samples", status_code=303)


# ---- JSON API ----

@router.get("/api/samples")
def api_list(
    q: str | None = None,
    opportunity_id: int | None = None,
    db: Session = Depends(get_db),
):
    return [_serialize(s) for s in _apply_filters(db, q, opportunity_id).all()]


@router.get("/api/samples/{sample_id}")
def api_get(sample_id: int, db: Session = Depends(get_db)):
    sample = db.get(Sample, sample_id)
    if sample is None:
        raise HTTPException(status_code=404, detail="not found")
    return _serialize(sample)


@router.post("/api/samples", status_code=201)
def api_create(payload: dict, db: Session = Depends(get_db)):
    if not (payload.get("product_name") or "").strip():
        raise HTTPException(status_code=400, detail="product_name is required")
    if not parse_int(payload.get("opportunity_id")):
        raise HTTPException(status_code=400, detail="opportunity_id is required")
    sample = Sample(
        opportunity_id=int(payload["opportunity_id"]),
        product_name=payload["product_name"].strip(),
        quantity=parse_int(payload.get("quantity"), 1) or 1,
        fee=parse_decimal(payload.get("fee")),
        currency=(payload.get("currency") or "USD").strip().upper()[:3],
        tracking_number=(payload.get("tracking_number") or "").strip(),
        shipped_date=parse_date(payload.get("shipped_date")),
        delivered_date=parse_date(payload.get("delivered_date")),
        feedback=(payload.get("feedback") or "").strip(),
    )
    db.add(sample)
    db.commit()
    db.refresh(sample)
    return _serialize(sample)


@router.put("/api/samples/{sample_id}")
def api_update(sample_id: int, payload: dict, db: Session = Depends(get_db)):
    sample = db.get(Sample, sample_id)
    if sample is None:
        raise HTTPException(status_code=404, detail="not found")
    if "opportunity_id" in payload and parse_int(payload.get("opportunity_id")):
        sample.opportunity_id = int(payload["opportunity_id"])
    if "product_name" in payload:
        sample.product_name = (payload["product_name"] or "").strip()
    if "quantity" in payload:
        sample.quantity = parse_int(payload.get("quantity"), 1) or 1
    if "fee" in payload:
        sample.fee = parse_decimal(payload.get("fee"))
    if "currency" in payload:
        sample.currency = (payload["currency"] or "USD").strip().upper()[:3]
    if "tracking_number" in payload:
        sample.tracking_number = (payload["tracking_number"] or "").strip()
    if "shipped_date" in payload:
        sample.shipped_date = parse_date(payload.get("shipped_date"))
    if "delivered_date" in payload:
        sample.delivered_date = parse_date(payload.get("delivered_date"))
    if "feedback" in payload:
        sample.feedback = (payload["feedback"] or "").strip()
    db.commit()
    return _serialize(sample)


@router.delete("/api/samples/{sample_id}")
def api_delete(sample_id: int, db: Session = Depends(get_db)):
    sample = db.get(Sample, sample_id)
    if sample is None:
        raise HTTPException(status_code=404, detail="not found")
    db.delete(sample)
    db.commit()
    return {"deleted": sample_id}
