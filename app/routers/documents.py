"""Proforma invoices + sales contracts — list, detail, PDF download,
and generation from a quote.

Generation lives on the quote detail page ("生成形式发票" /
"生成销售合同"); the opportunity page links to the quote, so a
confirmed (成交） opportunity reaches the same entry points through
its quotes. Documents are frozen snapshots — the PDF always renders
from the stored snapshot, never from the live quote.
"""

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import (
    ProformaInvoice,
    Quote,
    SalesContract,
)
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query, parse_date
from app.services.auth import get_current_user
from app.services.documents import (
    create_proforma_invoice,
    create_sales_contract,
    proforma_invoice_pdf,
    quote_documents,
    sales_contract_pdf,
    validate_quote_for_document,
)

router = APIRouter(tags=["documents"])


def _serialize_pi(pi: ProformaInvoice) -> dict:
    snap = pi.data
    buyer = snap.get("buyer") or {}
    return {
        "id": pi.id,
        "number": pi.pi_number,
        "quote_id": pi.quote_id,
        "opportunity_id": pi.opportunity_id,
        "buyer_company": buyer.get("company", ""),
        "buyer_person": buyer.get("person", ""),
        "currency": snap.get("currency") or "USD",
        "quote_number": snap.get("quote_number", ""),
        "created_at": pi.created_at,
    }


def _serialize_contract(contract: SalesContract) -> dict:
    snap = contract.data
    buyer = snap.get("buyer") or {}
    return {
        "id": contract.id,
        "number": contract.contract_number,
        "quote_id": contract.quote_id,
        "opportunity_id": contract.opportunity_id,
        "buyer_company": buyer.get("company", ""),
        "buyer_person": buyer.get("person", ""),
        "currency": snap.get("currency") or "USD",
        "quote_number": snap.get("quote_number", ""),
        "sign_date": contract.sign_date,
        "created_at": contract.created_at,
    }


def _snapshot_totals(snap: dict) -> dict:
    """Subtotal / grand total from a frozen snapshot (same rules as
    the PDF: line amounts sum, zero/empty adjustments ignored)."""
    lines = snap.get("lines") or []
    if lines:
        subtotal = sum(float(item.get("amount") or 0) for item in lines)
    else:
        subtotal = (
            float(snap["header_amount"])
            if snap.get("header_amount") is not None
            else None
        )
    grand_total = None
    if subtotal is not None:
        grand_total = float(subtotal)
        if snap.get("setup_fee"):
            grand_total += float(snap["setup_fee"])
        if snap.get("discount"):
            grand_total -= float(snap["discount"])
        if snap.get("freight"):
            grand_total += float(snap["freight"])
    return {"subtotal": subtotal, "grand_total": grand_total}


@router.get("/sales-docs")
def list_page(request: Request, db: Session = Depends(get_db)):
    # Two lists on one page, so each gets its own page param
    # (pi_page / contract_page); each pager's links preserve the
    # other list's page, so flipping one list never resets the other.
    pi_pagination = paginate_query(
        db.query(ProformaInvoice).order_by(ProformaInvoice.id.desc()),
        request,
        page_param="pi_page",
    )
    contract_pagination = paginate_query(
        db.query(SalesContract).order_by(SalesContract.id.desc()),
        request,
        page_param="contract_page",
    )
    return templates.TemplateResponse(
        request,
        "sales_docs/list.html",
        page_ctx(
            request,
            "sales_docs",
            proforma_invoices=[
                _serialize_pi(pi) for pi in pi_pagination.items
            ],
            sales_contracts=[
                _serialize_contract(c) for c in contract_pagination.items
            ],
            pi_pagination=pi_pagination,
            contract_pagination=contract_pagination,
        ),
    )


@router.get("/sales-docs/pi/{pi_id}")
def pi_detail_page(pi_id: int, request: Request, db: Session = Depends(get_db)):
    pi = db.get(ProformaInvoice, pi_id)
    if pi is None:
        return RedirectResponse(url="/sales-docs", status_code=303)
    snap = pi.data
    return templates.TemplateResponse(
        request,
        "sales_docs/pi_detail.html",
        page_ctx(
            request,
            "sales_docs",
            pi=pi,
            snapshot=snap,
            buyer=snap.get("buyer") or {},
            seller=snap.get("seller") or {},
            bank=snap.get("bank") or {},
            lines=snap.get("lines") or [],
            totals=_snapshot_totals(snap),
        ),
    )


@router.get("/sales-docs/pi/{pi_id}/pdf")
def pi_pdf_page(pi_id: int, db: Session = Depends(get_db)):
    pi = db.get(ProformaInvoice, pi_id)
    if pi is None:
        raise HTTPException(status_code=404, detail="not found")
    return Response(
        content=proforma_invoice_pdf(pi, settings),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="proforma-invoice-{pi.pi_number}.pdf"'
        },
    )


@router.get("/sales-docs/contracts/{contract_id}")
def contract_detail_page(
    contract_id: int, request: Request, db: Session = Depends(get_db)
):
    contract = db.get(SalesContract, contract_id)
    if contract is None:
        return RedirectResponse(url="/sales-docs", status_code=303)
    snap = contract.data
    return templates.TemplateResponse(
        request,
        "sales_docs/contract_detail.html",
        page_ctx(
            request,
            "sales_docs",
            contract=contract,
            snapshot=snap,
            buyer=snap.get("buyer") or {},
            seller=snap.get("seller") or {},
            lines=snap.get("lines") or [],
            clauses=snap.get("clauses") or [],
            totals=_snapshot_totals(snap),
        ),
    )


@router.get("/sales-docs/contracts/{contract_id}/pdf")
def contract_pdf_page(contract_id: int, db: Session = Depends(get_db)):
    contract = db.get(SalesContract, contract_id)
    if contract is None:
        raise HTTPException(status_code=404, detail="not found")
    return Response(
        content=sales_contract_pdf(contract, settings),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="sales-contract-{contract.contract_number}.pdf"'
        },
    )


# ---- Generation from a quote ----


def _back_to_quote(quote_id, message):
    from urllib.parse import quote as _uq

    return RedirectResponse(
        url=f"/quotes/{quote_id}?error={_uq(message)}", status_code=303)


@router.post("/quotes/{quote_id}/generate-pi")
def generate_pi_page(quote_id: int, confirm_duplicate: str = Form(""),
                     db: Session = Depends(get_db),
                     current_user=Depends(get_current_user)):
    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    errors = validate_quote_for_document(db, quote)
    if errors:
        return _back_to_quote(quote_id, "；".join(errors))
    existing = quote_documents(db, quote_id)["proforma_invoices"]
    if existing and confirm_duplicate not in ("1", "on", "true", "yes"):
        return _back_to_quote(
            quote_id,
            f"该报价已有形式发票 {existing[0].pi_number}，"
            "如需再生成一张请勾选确认后重试")
    pi = create_proforma_invoice(db, quote, settings,
                                 creator_id=current_user.id)
    return RedirectResponse(url=f"/sales-docs/pi/{pi.id}", status_code=303)


@router.post("/quotes/{quote_id}/generate-contract")
def generate_contract_page(
    quote_id: int,
    sign_date: str = Form(""),
    confirm_duplicate: str = Form(""),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    errors = validate_quote_for_document(db, quote)
    if errors:
        return _back_to_quote(quote_id, "；".join(errors))
    existing = quote_documents(db, quote_id)["sales_contracts"]
    if existing and confirm_duplicate not in ("1", "on", "true", "yes"):
        return _back_to_quote(
            quote_id,
            f"该报价已有销售合同 {existing[0].contract_number}，"
            "如需再生成一份请勾选确认后重试")
    # Signing date defaults to today (auto-generated); the form lets
    # the user change it when the actual signing day differs.
    parsed = parse_date(sign_date)
    contract = create_sales_contract(
        db, quote, settings, sign_date=parsed or date.today(),
        creator_id=current_user.id,
    )
    return RedirectResponse(
        url=f"/sales-docs/contracts/{contract.id}", status_code=303
    )
