"""Quotes — list, create, edit, delete (pages + JSON API).

A quote may belong to an opportunity (or to none — the opportunity
select is optional since 2026-11-29); when linked, the company is
reached through it. The list is sorted by validity date so expiring
quotes surface first.
"""

from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import Company, Opportunity, Product, Quote, QuoteLineItem
from app.rendering import templates
from app.routers.common import page_ctx, parse_date, parse_decimal, parse_int
from app.services.quote_pdf import build_quote_pdf

router = APIRouter(tags=["quotes"])


def _serialize(q: Quote) -> dict:
    return {
        "id": q.id,
        "opportunity_id": q.opportunity_id,
        "quote_number": q.quote_number,
        "amount": float(q.amount) if q.amount is not None else None,
        "total": float(q.total) if q.total is not None else None,
        "currency": q.currency,
        "valid_until": q.valid_until.isoformat() if q.valid_until else None,
        "incoterms": q.incoterms,
        "moq": q.moq,
        "payment_terms": q.payment_terms,
        "file_url": q.file_url,
        "notes": q.notes,
        "created_at": q.created_at.isoformat() if q.created_at else None,
        "lines": [
            {
                "id": line.id,
                "product_id": line.product_id,
                "description": line.description,
                "quantity": line.quantity,
                "unit_price": float(line.unit_price) if line.unit_price is not None else None,
                "amount": float(line.amount) if line.amount is not None else None,
            }
            for line in (q.lines or [])
        ],
    }


def _days_left(q: Quote) -> int | None:
    if not q.valid_until:
        return None
    return (q.valid_until - date.today()).days


def _apply_filters(db: Session, q: str | None, opportunity_id: int | None):
    query = db.query(Quote)
    if q:
        like = f"%{q}%"
        query = query.filter(Quote.quote_number.ilike(like))
    if opportunity_id:
        query = query.filter(Quote.opportunity_id == opportunity_id)
    return query.order_by(Quote.valid_until.asc().nulls_last(), Quote.id.desc())


def _opp_map(db: Session):
    opps = db.query(Opportunity).order_by(Opportunity.id.desc()).all()
    companies = {c.id: c.name for c in db.query(Company).all()}
    return opps, companies


def _build_lines(db: Session, raw_lines: list[dict]) -> list[QuoteLineItem]:
    """Turn submitted line rows into QuoteLineItem objects.

    A row with neither a product nor a description is skipped. Picking a
    product fills the description and unit price from the catalogue when
    the row leaves them blank. Amount is always quantity x unit price.
    """
    products = {p.id: p for p in db.query(Product).all()}
    lines = []
    for raw in raw_lines:
        product_id = parse_int(raw.get("product_id"))
        product = products.get(product_id) if product_id else None
        description = (raw.get("description") or "").strip()
        if product is not None and not description:
            description = product.name
        if not description and product is None:
            continue
        unit_price = parse_decimal(raw.get("unit_price"))
        if unit_price is None and product is not None:
            unit_price = product.default_price
        quantity = parse_int(raw.get("quantity"), 1) or 1
        amount = (
            Decimal(quantity) * unit_price
            if unit_price is not None
            else None
        )
        lines.append(
            QuoteLineItem(
                product_id=product.id if product else None,
                description=description,
                quantity=quantity,
                unit_price=unit_price,
                amount=amount,
            )
        )
    return lines


async def _parse_form_lines(request: Request, db: Session) -> list[QuoteLineItem]:
    """Parse the repeated line_* fields of the quote HTML form."""
    form = await request.form()
    raw = []
    for pid, desc, qty, price in zip(
        form.getlist("line_product_id"),
        form.getlist("line_description"),
        form.getlist("line_quantity"),
        form.getlist("line_unit_price"),
    ):
        raw.append(
            {
                "product_id": pid,
                "description": desc,
                "quantity": qty,
                "unit_price": price,
            }
        )
    return _build_lines(db, raw)


# ---- Pages ----

@router.get("/quotes")
def list_page(
    request: Request,
    q: str | None = None,
    opportunity_id: int | None = None,
    db: Session = Depends(get_db),
):
    quotes = _apply_filters(db, q, opportunity_id).all()
    opps, companies = _opp_map(db)
    opp_map = {o.id: o for o in opps}
    return templates.TemplateResponse(
        request,
        "quotes/list.html",
        page_ctx(
            request,
            "quotes",
            quotes=quotes,
            opportunities=opps,
            opp_map=opp_map,
            companies=companies,
            days_left={quote.id: _days_left(quote) for quote in quotes},
            q=q or "",
            opportunity_id=opportunity_id or "",
        ),
    )


@router.get("/quotes/new")
def new_page(
    request: Request,
    opportunity_id: int | None = None,
    db: Session = Depends(get_db),
):
    opps, companies = _opp_map(db)
    products = db.query(Product).order_by(Product.name.asc()).all()
    return templates.TemplateResponse(
        request,
        "quotes/form.html",
        page_ctx(
            request,
            "quotes",
            quote=None,
            opportunities=opps,
            companies=companies,
            products=products,
            preselect_opportunity=opportunity_id or "",
            error="",
        ),
    )


@router.post("/quotes/new")
async def create_page(
    request: Request,
    opportunity_id: str = Form(""),
    quote_number: str = Form(...),
    amount: str = Form(""),
    currency: str = Form("USD"),
    valid_until: str = Form(""),
    incoterms: str = Form(""),
    moq: str = Form(""),
    payment_terms: str = Form(""),
    file_url: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    opp_id = parse_int(opportunity_id)
    if db.query(Quote).filter(Quote.quote_number == quote_number.strip()).first():
        opps, companies = _opp_map(db)
        products = db.query(Product).order_by(Product.name.asc()).all()
        return templates.TemplateResponse(
            request,
            "quotes/form.html",
            page_ctx(
                request,
                "quotes",
                quote=None,
                opportunities=opps,
                companies=companies,
                products=products,
                preselect_opportunity=opportunity_id,
                error=f"报价编号 {quote_number.strip()} 已存在",
            ),
            status_code=400,
        )
    quote = Quote(
        opportunity_id=opp_id,
        quote_number=quote_number.strip(),
        amount=parse_decimal(amount),
        currency=(currency or "USD").strip().upper()[:3],
        valid_until=parse_date(valid_until),
        incoterms=incoterms.strip().upper()[:10],
        moq=parse_int(moq),
        payment_terms=payment_terms.strip(),
        file_url=file_url.strip(),
        notes=notes.strip(),
    )
    db.add(quote)
    db.flush()
    for line in await _parse_form_lines(request, db):
        line.quote_id = quote.id
        db.add(line)
    db.commit()
    return RedirectResponse(url=f"/quotes/{quote.id}", status_code=303)


@router.get("/quotes/{quote_id}")
def detail_page(request: Request, quote_id: int, db: Session = Depends(get_db)):
    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    opps, companies = _opp_map(db)
    products = db.query(Product).order_by(Product.name.asc()).all()
    opp = db.get(Opportunity, quote.opportunity_id)
    company_name = companies.get(opp.company_id, "") if opp else ""
    return templates.TemplateResponse(
        request,
        "quotes/detail.html",
        page_ctx(
            request,
            "quotes",
            quote=quote,
            opportunity=opp,
            company_name=company_name,
            products=products,
            days_left=_days_left(quote),
        ),
    )


@router.get("/quotes/{quote_id}/pdf")
def pdf_page(quote_id: int, db: Session = Depends(get_db)):
    """Download the quote as a branded PDF."""
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="not found")
    opp = db.get(Opportunity, quote.opportunity_id)
    company_name = ""
    person_name = ""
    company_country = ""
    company_website = ""
    if opp is not None:
        company = db.get(Company, opp.company_id)
        if company is not None:
            company_name = company.name
            company_country = company.country or ""
            company_website = company.website or ""
        if opp.person is not None:
            person_name = opp.person.name
    pdf_bytes = build_quote_pdf(
        quote,
        company_name,
        person_name,
        settings,
        company_country=company_country,
        company_website=company_website,
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="quotation-{quote.quote_number}.pdf"'
        },
    )


@router.get("/quotes/{quote_id}/edit")
def edit_page(request: Request, quote_id: int, db: Session = Depends(get_db)):
    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    opps, companies = _opp_map(db)
    products = db.query(Product).order_by(Product.name.asc()).all()
    return templates.TemplateResponse(
        request,
        "quotes/form.html",
        page_ctx(
            request,
            "quotes",
            quote=quote,
            opportunities=opps,
            companies=companies,
            products=products,
            preselect_opportunity=quote.opportunity_id,
            error="",
        ),
    )


@router.post("/quotes/{quote_id}/edit")
async def update_page(
    request: Request,
    quote_id: int,
    opportunity_id: str = Form(""),
    quote_number: str = Form(...),
    amount: str = Form(""),
    currency: str = Form("USD"),
    valid_until: str = Form(""),
    incoterms: str = Form(""),
    moq: str = Form(""),
    payment_terms: str = Form(""),
    file_url: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    quote.opportunity_id = parse_int(opportunity_id)
    quote.quote_number = quote_number.strip()
    quote.amount = parse_decimal(amount)
    quote.currency = (currency or "USD").strip().upper()[:3]
    quote.valid_until = parse_date(valid_until)
    quote.incoterms = incoterms.strip().upper()[:10]
    quote.moq = parse_int(moq)
    quote.payment_terms = payment_terms.strip()
    quote.file_url = file_url.strip()
    quote.notes = notes.strip()
    new_lines = await _parse_form_lines(request, db)
    for old in list(quote.lines):
        db.delete(old)
    for line in new_lines:
        line.quote_id = quote.id
        db.add(line)
    db.commit()
    return RedirectResponse(url=f"/quotes/{quote.id}", status_code=303)


@router.post("/quotes/{quote_id}/delete")
def delete_page(quote_id: int, db: Session = Depends(get_db)):
    quote = db.get(Quote, quote_id)
    if quote is not None:
        db.delete(quote)
        db.commit()
    return RedirectResponse(url="/quotes", status_code=303)


@router.post("/quotes/{quote_id}/lines")
def add_line_page(
    quote_id: int,
    product_id: str = Form(""),
    description: str = Form(""),
    quantity: str = Form("1"),
    unit_price: str = Form(""),
    db: Session = Depends(get_db),
):
    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    lines = _build_lines(
        db,
        [
            {
                "product_id": product_id,
                "description": description,
                "quantity": quantity,
                "unit_price": unit_price,
            }
        ],
    )
    for line in lines:
        line.quote_id = quote.id
        db.add(line)
    db.commit()
    return RedirectResponse(url=f"/quotes/{quote.id}", status_code=303)


@router.post("/quotes/{quote_id}/lines/{line_id}/delete")
def delete_line_page(quote_id: int, line_id: int, db: Session = Depends(get_db)):
    line = db.get(QuoteLineItem, line_id)
    if line is not None and line.quote_id == quote_id:
        db.delete(line)
        db.commit()
    return RedirectResponse(url=f"/quotes/{quote_id}", status_code=303)


# ---- JSON API ----

@router.get("/api/quotes")
def api_list(
    q: str | None = None,
    opportunity_id: int | None = None,
    db: Session = Depends(get_db),
):
    return [_serialize(x) for x in _apply_filters(db, q, opportunity_id).all()]


@router.get("/api/quotes/{quote_id}")
def api_get(quote_id: int, db: Session = Depends(get_db)):
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="not found")
    return _serialize(quote)


@router.post("/api/quotes", status_code=201)
def api_create(payload: dict, db: Session = Depends(get_db)):
    if not (payload.get("quote_number") or "").strip():
        raise HTTPException(status_code=400, detail="quote_number is required")
    if (
        db.query(Quote)
        .filter(Quote.quote_number == payload["quote_number"].strip())
        .first()
    ):
        raise HTTPException(status_code=400, detail="quote_number already exists")
    quote = Quote(
        opportunity_id=parse_int(payload.get("opportunity_id")),
        quote_number=payload["quote_number"].strip(),
        amount=parse_decimal(payload.get("amount")),
        currency=(payload.get("currency") or "USD").strip().upper()[:3],
        valid_until=parse_date(payload.get("valid_until")),
        incoterms=(payload.get("incoterms") or "").strip().upper()[:10],
        moq=parse_int(payload.get("moq")),
        payment_terms=(payload.get("payment_terms") or "").strip(),
        file_url=(payload.get("file_url") or "").strip(),
        notes=(payload.get("notes") or "").strip(),
    )
    db.add(quote)
    db.flush()
    for line in _build_lines(db, payload.get("lines") or []):
        line.quote_id = quote.id
        db.add(line)
    db.commit()
    db.refresh(quote)
    return _serialize(quote)


@router.put("/api/quotes/{quote_id}")
def api_update(quote_id: int, payload: dict, db: Session = Depends(get_db)):
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="not found")
    if "opportunity_id" in payload:
        # Accepts null / "" to clear the link; the opportunity is optional.
        quote.opportunity_id = parse_int(payload.get("opportunity_id"))
    if "quote_number" in payload:
        quote.quote_number = (payload["quote_number"] or "").strip()
    if "amount" in payload:
        quote.amount = parse_decimal(payload.get("amount"))
    if "currency" in payload:
        quote.currency = (payload["currency"] or "USD").strip().upper()[:3]
    if "valid_until" in payload:
        quote.valid_until = parse_date(payload.get("valid_until"))
    if "incoterms" in payload:
        quote.incoterms = (payload["incoterms"] or "").strip().upper()[:10]
    if "moq" in payload:
        quote.moq = parse_int(payload.get("moq"))
    if "payment_terms" in payload:
        quote.payment_terms = (payload["payment_terms"] or "").strip()
    if "file_url" in payload:
        quote.file_url = (payload["file_url"] or "").strip()
    if "notes" in payload:
        quote.notes = (payload["notes"] or "").strip()
    if "lines" in payload:
        for old in list(quote.lines):
            db.delete(old)
        for line in _build_lines(db, payload.get("lines") or []):
            line.quote_id = quote.id
            db.add(line)
    db.commit()
    return _serialize(quote)


@router.delete("/api/quotes/{quote_id}")
def api_delete(quote_id: int, db: Session = Depends(get_db)):
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="not found")
    db.delete(quote)
    db.commit()
    return {"deleted": quote_id}


@router.post("/api/quotes/{quote_id}/lines", status_code=201)
def api_add_line(quote_id: int, payload: dict, db: Session = Depends(get_db)):
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="not found")
    lines = _build_lines(db, [payload])
    if not lines:
        raise HTTPException(
            status_code=400, detail="description or product_id is required"
        )
    line = lines[0]
    line.quote_id = quote.id
    db.add(line)
    db.commit()
    db.refresh(line)
    return {
        "id": line.id,
        "product_id": line.product_id,
        "description": line.description,
        "quantity": line.quantity,
        "unit_price": float(line.unit_price) if line.unit_price is not None else None,
        "amount": float(line.amount) if line.amount is not None else None,
    }


@router.delete("/api/quotes/{quote_id}/lines/{line_id}")
def api_delete_line(quote_id: int, line_id: int, db: Session = Depends(get_db)):
    line = db.get(QuoteLineItem, line_id)
    if line is None or line.quote_id != quote_id:
        raise HTTPException(status_code=404, detail="not found")
    db.delete(line)
    db.commit()
    return {"deleted": line_id}
