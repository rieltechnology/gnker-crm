"""Quotes — list, create, edit, delete (pages + JSON API).

A quote belongs to an opportunity; the company is reached through it.
The list is sorted by validity date so expiring quotes surface first.
"""

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Opportunity, Quote
from app.rendering import templates
from app.routers.common import page_ctx, parse_date, parse_decimal, parse_int

router = APIRouter(tags=["quotes"])


def _serialize(q: Quote) -> dict:
    return {
        "id": q.id,
        "opportunity_id": q.opportunity_id,
        "quote_number": q.quote_number,
        "amount": float(q.amount) if q.amount is not None else None,
        "currency": q.currency,
        "valid_until": q.valid_until.isoformat() if q.valid_until else None,
        "incoterms": q.incoterms,
        "moq": q.moq,
        "payment_terms": q.payment_terms,
        "file_url": q.file_url,
        "created_at": q.created_at.isoformat() if q.created_at else None,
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
    return templates.TemplateResponse(
        request,
        "quotes/form.html",
        page_ctx(
            request,
            "quotes",
            quote=None,
            opportunities=opps,
            companies=companies,
            preselect_opportunity=opportunity_id or "",
            error="",
        ),
    )


@router.post("/quotes/new")
def create_page(
    request: Request,
    opportunity_id: int = Form(...),
    quote_number: str = Form(...),
    amount: str = Form(""),
    currency: str = Form("USD"),
    valid_until: str = Form(""),
    incoterms: str = Form(""),
    moq: str = Form(""),
    payment_terms: str = Form(""),
    file_url: str = Form(""),
    db: Session = Depends(get_db),
):
    if db.query(Quote).filter(Quote.quote_number == quote_number.strip()).first():
        opps, companies = _opp_map(db)
        return templates.TemplateResponse(
            request,
            "quotes/form.html",
            page_ctx(
                request,
                "quotes",
                quote=None,
                opportunities=opps,
                companies=companies,
                preselect_opportunity=opportunity_id,
                error=f"报价编号 {quote_number.strip()} 已存在",
            ),
            status_code=400,
        )
    quote = Quote(
        opportunity_id=opportunity_id,
        quote_number=quote_number.strip(),
        amount=parse_decimal(amount),
        currency=(currency or "USD").strip().upper()[:3],
        valid_until=parse_date(valid_until),
        incoterms=incoterms.strip().upper()[:10],
        moq=parse_int(moq),
        payment_terms=payment_terms.strip(),
        file_url=file_url.strip(),
    )
    db.add(quote)
    db.commit()
    return RedirectResponse(url="/quotes", status_code=303)


@router.get("/quotes/{quote_id}/edit")
def edit_page(request: Request, quote_id: int, db: Session = Depends(get_db)):
    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    opps, companies = _opp_map(db)
    return templates.TemplateResponse(
        request,
        "quotes/form.html",
        page_ctx(
            request,
            "quotes",
            quote=quote,
            opportunities=opps,
            companies=companies,
            preselect_opportunity=quote.opportunity_id,
            error="",
        ),
    )


@router.post("/quotes/{quote_id}/edit")
def update_page(
    quote_id: int,
    opportunity_id: int = Form(...),
    quote_number: str = Form(...),
    amount: str = Form(""),
    currency: str = Form("USD"),
    valid_until: str = Form(""),
    incoterms: str = Form(""),
    moq: str = Form(""),
    payment_terms: str = Form(""),
    file_url: str = Form(""),
    db: Session = Depends(get_db),
):
    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    quote.opportunity_id = opportunity_id
    quote.quote_number = quote_number.strip()
    quote.amount = parse_decimal(amount)
    quote.currency = (currency or "USD").strip().upper()[:3]
    quote.valid_until = parse_date(valid_until)
    quote.incoterms = incoterms.strip().upper()[:10]
    quote.moq = parse_int(moq)
    quote.payment_terms = payment_terms.strip()
    quote.file_url = file_url.strip()
    db.commit()
    return RedirectResponse(url="/quotes", status_code=303)


@router.post("/quotes/{quote_id}/delete")
def delete_page(quote_id: int, db: Session = Depends(get_db)):
    quote = db.get(Quote, quote_id)
    if quote is not None:
        db.delete(quote)
        db.commit()
    return RedirectResponse(url="/quotes", status_code=303)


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
    if not parse_int(payload.get("opportunity_id")):
        raise HTTPException(status_code=400, detail="opportunity_id is required")
    if (
        db.query(Quote)
        .filter(Quote.quote_number == payload["quote_number"].strip())
        .first()
    ):
        raise HTTPException(status_code=400, detail="quote_number already exists")
    quote = Quote(
        opportunity_id=int(payload["opportunity_id"]),
        quote_number=payload["quote_number"].strip(),
        amount=parse_decimal(payload.get("amount")),
        currency=(payload.get("currency") or "USD").strip().upper()[:3],
        valid_until=parse_date(payload.get("valid_until")),
        incoterms=(payload.get("incoterms") or "").strip().upper()[:10],
        moq=parse_int(payload.get("moq")),
        payment_terms=(payload.get("payment_terms") or "").strip(),
        file_url=(payload.get("file_url") or "").strip(),
    )
    db.add(quote)
    db.commit()
    db.refresh(quote)
    return _serialize(quote)


@router.put("/api/quotes/{quote_id}")
def api_update(quote_id: int, payload: dict, db: Session = Depends(get_db)):
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="not found")
    if "opportunity_id" in payload and parse_int(payload.get("opportunity_id")):
        quote.opportunity_id = int(payload["opportunity_id"])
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
