"""Samples — list, create, edit, delete (pages + JSON API)."""

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Opportunity, Product, Sample
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query, parse_date, parse_decimal, parse_int
from app.services.auth import get_current_user
from app.services.permissions import log_audit

router = APIRouter(tags=["samples"])


def _serialize(s: Sample) -> dict:
    return {
        "id": s.id,
        "opportunity_id": s.opportunity_id,
        "product_id": s.product_id,
        "product_name": s.product_name,
        "quantity": s.quantity,
        "fee": float(s.fee) if s.fee is not None else None,
        "currency": s.currency,
        "tracking_number": s.tracking_number,
        "shipped_date": s.shipped_date.isoformat() if s.shipped_date else None,
        "delivered_date": s.delivered_date.isoformat() if s.delivered_date else None,
        "feedback": s.feedback,
        "owner_user_id": s.owner_user_id,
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


def _validate(quantity, fee, shipped, delivered) -> str:
    if quantity is not None and quantity < 0:
        return "样品数量不能为负数"
    if fee is not None and fee < 0:
        return "样品费用不能为负数"
    if shipped and delivered and delivered < shipped:
        return "签收日期不能早于寄出日期"
    return ""


def _owner_for(db, opportunity_id, creator_id):
    opp = (db.query(Opportunity)
           .execution_options(skip_ownership_filter=True)
           .filter(Opportunity.id == opportunity_id).first()
           if opportunity_id else None)
    if opp is not None and opp.owner_user_id:
        return opp.owner_user_id
    return creator_id


def _products(db):
    return db.query(Product).order_by(Product.name.asc()).all()


def _valid_product_id(db, raw):
    pid = parse_int(raw)
    if pid and db.get(Product, pid) is not None:
        return pid
    return None


def _form_error(request, db, sample, opportunity_id, error):
    opps, companies = _opp_map(db)
    return templates.TemplateResponse(
        request, "samples/form.html",
        page_ctx(request, "samples", sample=sample, opportunities=opps,
                 companies=companies, products=_products(db),
                 preselect_opportunity=opportunity_id, error=error),
        status_code=400,
    )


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
            product_map={p.id: p for p in _products(db)},
            q=q or "",
            opportunity_id=opportunity_id or "",
        ),
    )


@router.get("/samples/new")
def new_page(
    request: Request,
    opportunity_id: int | None = None,
    product_id: int | None = None,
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
            products=_products(db),
            preselect_product=_valid_product_id(db, product_id) or "",
            preselect_opportunity=opportunity_id or "",
            error="",
        ),
    )


@router.post("/samples/new")
def create_page(
    request: Request,
    opportunity_id: int = Form(...),
    product_name: str = Form(""),
    product_id: str = Form(""),
    quantity: str = Form("1"),
    fee: str = Form(""),
    currency: str = Form("USD"),
    tracking_number: str = Form(""),
    shipped_date: str = Form(""),
    delivered_date: str = Form(""),
    feedback: str = Form(""),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    qty = parse_int(quantity, 1)
    qty = 1 if qty is None else qty
    err = _validate(qty, parse_decimal(fee),
                    parse_date(shipped_date), parse_date(delivered_date))
    if err:
        return _form_error(request, db, None, opportunity_id, err)
    pid = _valid_product_id(db, product_id)
    product = db.get(Product, pid) if pid else None
    sample = Sample(
        opportunity_id=opportunity_id,
        owner_user_id=_owner_for(db, opportunity_id, current_user.id),
        product_id=pid,
        product_name=product_name.strip()
        or (product.name if product else ""),
        quantity=qty,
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
            product=db.get(Product, sample.product_id)
            if sample.product_id else None,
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
            products=_products(db),
            preselect_product=sample.product_id or "",
            preselect_opportunity=sample.opportunity_id,
            error="",
        ),
    )


@router.post("/samples/{sample_id}/edit")
def update_page(
    request: Request,
    sample_id: int,
    opportunity_id: int = Form(...),
    product_name: str = Form(""),
    product_id: str = Form(""),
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
    qty = parse_int(quantity, 1)
    qty = 1 if qty is None else qty
    err = _validate(qty, parse_decimal(fee),
                    parse_date(shipped_date), parse_date(delivered_date))
    if err:
        return _form_error(request, db, sample, opportunity_id, err)
    sample.opportunity_id = opportunity_id
    pid = _valid_product_id(db, product_id)
    product = db.get(Product, pid) if pid else None
    sample.product_id = pid
    sample.product_name = product_name.strip() or (
        product.name if product else sample.product_name)
    sample.quantity = qty
    sample.fee = parse_decimal(fee)
    sample.currency = (currency or "USD").strip().upper()[:3]
    sample.tracking_number = tracking_number.strip()
    sample.shipped_date = parse_date(shipped_date)
    sample.delivered_date = parse_date(delivered_date)
    sample.feedback = feedback.strip()
    db.commit()
    return RedirectResponse(url="/samples", status_code=303)


@router.post("/samples/{sample_id}/delete")
def delete_page(sample_id: int, db: Session = Depends(get_db),
                current_user=Depends(get_current_user)):
    sample = db.get(Sample, sample_id)
    if sample is not None:
        label = sample.product_name
        db.delete(sample)
        db.commit()
        log_audit(db, current_user, "delete", "sample", sample_id, label)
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
def api_create(payload: dict, db: Session = Depends(get_db),
               current_user=Depends(get_current_user)):
    if not (payload.get("product_name") or "").strip():
        raise HTTPException(status_code=400, detail="product_name is required")
    if not parse_int(payload.get("opportunity_id")):
        raise HTTPException(status_code=400, detail="opportunity_id is required")
    qty = parse_int(payload.get("quantity"), 1)
    qty = 1 if qty is None else qty
    err = _validate(qty, parse_decimal(payload.get("fee")),
                    parse_date(payload.get("shipped_date")),
                    parse_date(payload.get("delivered_date")))
    if err:
        raise HTTPException(status_code=400, detail=err)
    sample = Sample(
        product_id=_valid_product_id(db, payload.get("product_id")),
        opportunity_id=int(payload["opportunity_id"]),
        owner_user_id=_owner_for(
            db, int(payload["opportunity_id"]), current_user.id),
        product_name=payload["product_name"].strip(),
        quantity=qty,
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
    _qty = parse_int(payload.get("quantity"), sample.quantity) \
        if "quantity" in payload else sample.quantity
    _qty = sample.quantity if _qty is None else _qty
    err = _validate(
        _qty,
        parse_decimal(payload.get("fee")) if "fee" in payload else sample.fee,
        parse_date(payload.get("shipped_date"))
        if "shipped_date" in payload else sample.shipped_date,
        parse_date(payload.get("delivered_date"))
        if "delivered_date" in payload else sample.delivered_date,
    )
    if err:
        raise HTTPException(status_code=400, detail=err)
    if "opportunity_id" in payload and parse_int(payload.get("opportunity_id")):
        sample.opportunity_id = int(payload["opportunity_id"])
    if "product_id" in payload:
        sample.product_id = _valid_product_id(db, payload.get("product_id"))
    if "product_name" in payload:
        sample.product_name = (payload["product_name"] or "").strip()
    if "quantity" in payload:
        sample.quantity = _qty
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
def api_delete(sample_id: int, db: Session = Depends(get_db),
               current_user=Depends(get_current_user)):
    sample = db.get(Sample, sample_id)
    if sample is None:
        raise HTTPException(status_code=404, detail="not found")
    label = sample.product_name
    db.delete(sample)
    db.commit()
    log_audit(db, current_user, "delete", "sample", sample_id, label)
    return {"deleted": sample_id}
