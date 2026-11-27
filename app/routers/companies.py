"""Companies — list, detail, create, edit, delete (pages + JSON API)."""

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Opportunity, Quote, Sample
from app.rendering import templates
from app.routers.common import page_ctx

router = APIRouter(tags=["companies"])


def _serialize(c: Company) -> dict:
    return {
        "id": c.id,
        "name": c.name,
        "website": c.website,
        "country": c.country,
        "type": c.type,
        "source": c.source,
        "notes": c.notes,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


def _apply_filters(db: Session, q: str | None, type_: str | None, country: str | None):
    query = db.query(Company)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Company.name.ilike(like)) | (Company.website.ilike(like))
        )
    if type_:
        query = query.filter(Company.type == type_)
    if country:
        query = query.filter(Company.country == country)
    return query.order_by(Company.name.asc())


# ---- Pages ----

@router.get("/companies")
def list_page(
    request: Request,
    q: str | None = None,
    type: str | None = None,
    country: str | None = None,
    db: Session = Depends(get_db),
):
    companies = _apply_filters(db, q, type, country).all()
    types = sorted({c.type for c in db.query(Company).all() if c.type})
    countries = sorted({c.country for c in db.query(Company).all() if c.country})
    return templates.TemplateResponse(
        request,
        "companies/list.html",
        page_ctx(
            request,
            "companies",
            companies=companies,
            q=q or "",
            type=type or "",
            country=country or "",
            types=types,
            countries=countries,
        ),
    )


@router.get("/companies/new")
def new_page(request: Request):
    return templates.TemplateResponse(
        request, "companies/form.html", page_ctx(request, "companies", company=None)
    )


@router.post("/companies/new")
def create_page(
    name: str = Form(...),
    website: str = Form(""),
    country: str = Form(""),
    type: str = Form(""),
    source: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    company = Company(
        name=name.strip(),
        website=website.strip(),
        country=country.strip(),
        type=type.strip(),
        source=source.strip(),
        notes=notes.strip(),
    )
    db.add(company)
    db.commit()
    return RedirectResponse(url=f"/companies/{company.id}", status_code=303)


@router.get("/companies/{company_id}")
def detail_page(request: Request, company_id: int, db: Session = Depends(get_db)):
    company = db.get(Company, company_id)
    if company is None:
        return RedirectResponse(url="/companies", status_code=303)
    opportunities = (
        db.query(Opportunity)
        .filter(Opportunity.company_id == company_id)
        .order_by(Opportunity.id.desc())
        .all()
    )
    opp_ids = [o.id for o in opportunities]
    quotes = (
        db.query(Quote)
        .filter(Quote.opportunity_id.in_(opp_ids))
        .order_by(Quote.id.desc())
        .all()
        if opp_ids
        else []
    )
    samples = (
        db.query(Sample)
        .filter(Sample.opportunity_id.in_(opp_ids))
        .order_by(Sample.id.desc())
        .all()
        if opp_ids
        else []
    )
    return templates.TemplateResponse(
        request,
        "companies/detail.html",
        page_ctx(
            request,
            "companies",
            company=company,
            opportunities=opportunities,
            quotes=quotes,
            samples=samples,
        ),
    )


@router.get("/companies/{company_id}/edit")
def edit_page(request: Request, company_id: int, db: Session = Depends(get_db)):
    company = db.get(Company, company_id)
    if company is None:
        return RedirectResponse(url="/companies", status_code=303)
    return templates.TemplateResponse(
        request, "companies/form.html", page_ctx(request, "companies", company=company)
    )


@router.post("/companies/{company_id}/edit")
def update_page(
    company_id: int,
    name: str = Form(...),
    website: str = Form(""),
    country: str = Form(""),
    type: str = Form(""),
    source: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    company = db.get(Company, company_id)
    if company is None:
        return RedirectResponse(url="/companies", status_code=303)
    company.name = name.strip()
    company.website = website.strip()
    company.country = country.strip()
    company.type = type.strip()
    company.source = source.strip()
    company.notes = notes.strip()
    db.commit()
    return RedirectResponse(url=f"/companies/{company.id}", status_code=303)


@router.post("/companies/{company_id}/delete")
def delete_page(company_id: int, db: Session = Depends(get_db)):
    company = db.get(Company, company_id)
    if company is not None:
        db.delete(company)
        db.commit()
    return RedirectResponse(url="/companies", status_code=303)


# ---- JSON API ----

@router.get("/api/companies")
def api_list(
    q: str | None = None,
    type: str | None = None,
    country: str | None = None,
    db: Session = Depends(get_db),
):
    return [_serialize(c) for c in _apply_filters(db, q, type, country).all()]


@router.get("/api/companies/{company_id}")
def api_get(company_id: int, db: Session = Depends(get_db)):
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="not found")
    return _serialize(company)


@router.post("/api/companies", status_code=201)
def api_create(payload: dict, db: Session = Depends(get_db)):
    company = Company(
        name=(payload.get("name") or "").strip(),
        website=(payload.get("website") or "").strip(),
        country=(payload.get("country") or "").strip(),
        type=(payload.get("type") or "").strip(),
        source=(payload.get("source") or "").strip(),
        notes=(payload.get("notes") or "").strip(),
    )
    if not company.name:
        raise HTTPException(status_code=400, detail="name is required")
    db.add(company)
    db.commit()
    db.refresh(company)
    return _serialize(company)


@router.put("/api/companies/{company_id}")
def api_update(company_id: int, payload: dict, db: Session = Depends(get_db)):
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="not found")
    for field in ("name", "website", "country", "type", "source", "notes"):
        if field in payload:
            setattr(company, field, (payload[field] or "").strip())
    db.commit()
    return _serialize(company)


@router.delete("/api/companies/{company_id}")
def api_delete(company_id: int, db: Session = Depends(get_db)):
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="not found")
    db.delete(company)
    db.commit()
    return {"deleted": company_id}
