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
from app.models import Company, MailAccount, Opportunity, Product, Quote, QuoteLineItem
from app.models.quote import (
    QUOTE_STATUSES,
    QUOTE_STATUS_LABELS,
    QUOTE_STATUS_TRANSITIONS,
)
from app.models.opportunity import OpportunityStage
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query, parse_date, parse_decimal, parse_int
from app.services.documents import quote_documents
from app.services.quote_options import (
    DESTINATION_PORTS,
    INCOTERMS_2020,
    LOADING_PORTS,
    ORDER_TYPES,
    QUOTE_GUIDE_SECTIONS,
    SHIPPING_METHODS,
    validate_trade_fields,
)
from app.services import product_assets as asset_service
from app.services.mail_send import send_mail
from app.services.pipeline import _next_quote_number
from app.services.auth import get_current_user
from app.services.permissions import log_audit
from app.services.quote_pdf import build_quote_pdf

router = APIRouter(tags=["quotes"])


def _serialize(q: Quote) -> dict:
    return {
        "id": q.id,
        "opportunity_id": q.opportunity_id,
        "quote_number": q.quote_number,
        "amount": float(q.amount) if q.amount is not None else None,
        "total": float(q.total) if q.total is not None else None,
        "grand_total": float(q.grand_total) if q.grand_total is not None else None,
        "currency": q.currency,
        "valid_until": q.valid_until.isoformat() if q.valid_until else None,
        "incoterms": q.incoterms,
        "moq": q.moq,
        "payment_terms": q.payment_terms,
        "file_url": q.file_url,
        "notes": q.notes,
        "buyer_address": q.buyer_address,
        "template": (q.template or "A"),
        "lead_time": q.lead_time,
        "port_of_loading": q.port_of_loading,
        "destination_port": q.destination_port,
        "shipping_method": q.shipping_method,
        "order_type": q.order_type,
        "setup_fee": float(q.setup_fee) if q.setup_fee is not None else None,
        "discount": float(q.discount) if q.discount is not None else None,
        "freight": float(q.freight) if q.freight is not None else None,
        "remarks": q.remarks,
        "terms_override": q.terms_override,
        "show_images": bool(q.show_images),
        "total_cartons": q.total_cartons,
        "total_gw_kg": float(q.total_gw_kg) if q.total_gw_kg is not None else None,
        "total_volume_cbm": float(q.total_volume_cbm) if q.total_volume_cbm is not None else None,
        "status": q.effective_status,
        "status_label": q.status_label,
        "sent_at": q.sent_at.isoformat() if q.sent_at else None,
        "owner_user_id": q.owner_user_id,
        "created_at": q.created_at.isoformat() if q.created_at else None,
        "lines": [
            {
                "id": line.id,
                "product_id": line.product_id,
                "description": line.description,
                "quantity": line.quantity,
                "unit_price": float(line.unit_price) if line.unit_price is not None else None,
                "amount": float(line.amount) if line.amount is not None else None,
                "unit": line.unit,
                "hs_code": line.hs_code,
                "sku": line.sku,
                "packing": line.packing,
                "image": line.image,
                "customization": line.customization,
            }
            for line in (q.lines or [])
        ],
    }


def _days_left(q: Quote) -> int | None:
    if not q.valid_until:
        return None
    return (q.valid_until - date.today()).days


def _status_condition(status: str):
    """SQL condition matching Quote.effective_status exactly:
    expired = sent/viewed past valid_until; viewed also covers a
    sent quote whose share link was opened; a draft past its
    valid_until stays a draft (never sent, cannot expire)."""
    from sqlalchemy import and_, or_

    today = date.today()
    not_expired = or_(Quote.valid_until.is_(None),
                      Quote.valid_until >= today)
    if status == "expired":
        return and_(Quote.status.in_(("sent", "viewed")),
                    Quote.valid_until.isnot(None),
                    Quote.valid_until < today)
    if status == "viewed":
        return and_(
            or_(Quote.status == "viewed",
                and_(Quote.status == "sent", Quote.view_count > 0)),
            not_expired)
    if status == "sent":
        return and_(Quote.status == "sent", Quote.view_count == 0,
                    not_expired)
    if status in QUOTE_STATUSES:
        return Quote.status == status
    return None


def _apply_filters(db: Session, q: str | None, opportunity_id: int | None,
                   status: str = ""):
    query = db.query(Quote)
    if q:
        like = f"%{q}%"
        query = query.filter(Quote.quote_number.ilike(like))
    if opportunity_id:
        query = query.filter(Quote.opportunity_id == opportunity_id)
    cond = _status_condition(status)
    if cond is not None:
        query = query.filter(cond)
    return query.order_by(Quote.valid_until.asc().nulls_last(), Quote.id.desc())


def _opp_map(db: Session):
    opps = db.query(Opportunity).order_by(Opportunity.id.desc()).all()
    companies = {c.id: c.name for c in db.query(Company).all()}
    return opps, companies


def _quote_asset_groups(db, quote=None):
    """Current datasheets/certificates for the quote form/detail.

    Edit/detail: only products already on the quote. New quote: every
    product that has current assets, so the salesperson can grab them
    while filling the form.
    """
    if db is None:
        return []
    if quote is not None:
        product_ids = sorted({line.product_id for line in quote.lines if line.product_id})
        return asset_service.current_asset_groups(db, product_ids)
    return asset_service.current_asset_groups(db)


def _form_ctx(request, *, db=None, quote=None, opportunities=None, companies=None,
              products=None, preselect_opportunity="", error="", suggested_number="",
              prefill_company=None):
    """Template context for the quote form: the usual page context
    plus the trade-field option lists and the guidance sections."""
    return page_ctx(
        request,
        "quotes",
        quote=quote,
        opportunities=opportunities if opportunities is not None else [],
        companies=companies if companies is not None else {},
        products=products if products is not None else [],
        preselect_opportunity=preselect_opportunity,
        prefill_company=prefill_company,
        error=error,
        suggested_number=suggested_number,
        incoterms_list=INCOTERMS_2020,
        shipping_methods=SHIPPING_METHODS,
        shipping_method_values=[v for v, _ in SHIPPING_METHODS],
        order_types=ORDER_TYPES,
        order_type_values=[v for v, _ in ORDER_TYPES],
        loading_ports=LOADING_PORTS,
        destination_ports=DESTINATION_PORTS,
        guide_sections=QUOTE_GUIDE_SECTIONS,
        quote_asset_groups=_quote_asset_groups(db, quote),
        asset_today=date.today(),
    )


def _form_error(request, *, db=None, quote=None, opportunities=None, companies=None,
                products=None, preselect_opportunity="", error="", suggested_number=""):
    """Re-render the quote form with an error (HTTP 400), for the
    duplicate-number and invalid-option cases."""
    return templates.TemplateResponse(
        request,
        "quotes/form.html",
        _form_ctx(
            request,
            db=db,
            quote=quote,
            opportunities=opportunities,
            companies=companies,
            products=products,
            preselect_opportunity=preselect_opportunity,
            error=error,
        ),
        status_code=400,
    )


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
        quantity = parse_int(raw.get("quantity"), 1)
        if quantity is None:
            quantity = 1
        amount = (
            Decimal(quantity) * unit_price
            if unit_price is not None
            else None
        )
        unit = (raw.get("unit") or "").strip()
        if not unit and product is not None:
            unit = product.unit or ""
        lines.append(
            QuoteLineItem(
                product_id=product.id if product else None,
                description=description,
                quantity=quantity,
                unit_price=unit_price,
                amount=amount,
                unit=unit,
                hs_code=(raw.get("hs_code") or "").strip(),
                sku=(raw.get("sku") or "").strip(),
                packing=(raw.get("packing") or "").strip(),
                image=(raw.get("image") or "").strip(),
                customization=(raw.get("customization") or "").strip(),
            )
        )
    return lines


def _validate_lines(lines, discount=None, header_amount=None) -> str:
    """qty>=1, unit_price>=0, discount<=subtotal. '' when valid."""
    subtotal = Decimal("0")
    for line in lines:
        if line.quantity is None or line.quantity < 1:
            return "报价明细数量必须至少为 1"
        if line.unit_price is not None and line.unit_price < 0:
            return "报价明细单价不能为负数"
        if line.amount is not None:
            subtotal += Decimal(str(line.amount))
    if not lines and header_amount is not None:
        subtotal = Decimal(str(header_amount))
    if discount is not None:
        if discount < 0:
            return "折扣不能为负数"
        if discount > subtotal:
            return "折扣不能超过小计"
    return ""


def _owner_for(db, opportunity_id, creator_id):
    if opportunity_id:
        opp = (db.query(Opportunity)
               .execution_options(skip_ownership_filter=True)
               .filter(Opportunity.id == opportunity_id).first())
        if opp is not None and opp.owner_user_id:
            return opp.owner_user_id
    return creator_id


def _quote_fields_from_payload(payload: dict) -> dict:
    """New dual-template fields shared by the page forms and the API."""
    template = (payload.get("template") or "A")
    template = str(template).strip().upper()
    if template not in ("A", "B"):
        template = "A"
    show_images = payload.get("show_images")
    if isinstance(show_images, str):
        show_images = show_images.lower() in ("1", "true", "yes", "on")
    else:
        show_images = bool(show_images)
    return {
        "template": template,
        "lead_time": (payload.get("lead_time") or "").strip(),
        "port_of_loading": (payload.get("port_of_loading") or "").strip(),
        "destination_port": (payload.get("destination_port") or "").strip(),
        "shipping_method": (payload.get("shipping_method") or "").strip(),
        "order_type": (payload.get("order_type") or "").strip(),
        "setup_fee": parse_decimal(payload.get("setup_fee")),
        "discount": parse_decimal(payload.get("discount")),
        "freight": parse_decimal(payload.get("freight")),
        "remarks": (payload.get("remarks") or "").strip(),
        "terms_override": (payload.get("terms_override") or "").strip(),
        "buyer_address": (payload.get("buyer_address") or "").strip(),
        "show_images": show_images,
        "total_cartons": parse_int(payload.get("total_cartons")),
        "total_gw_kg": parse_decimal(payload.get("total_gw_kg")),
        "total_volume_cbm": parse_decimal(payload.get("total_volume_cbm")),
    }


async def _parse_form_lines(request: Request, db: Session) -> list[QuoteLineItem]:
    """Parse the repeated line_* fields of the quote HTML form.

    zip_longest (not zip): an older form / client may post only the four
    original line fields, and the newer lists would then be empty — zip
    would silently drop every row. Missing lists pad to "".
    """
    from itertools import zip_longest

    form = await request.form()
    raw = []
    for pid, desc, sku, qty, price, unit, hs, packing, image, custom in zip_longest(
        form.getlist("line_product_id"),
        form.getlist("line_description"),
        form.getlist("line_sku"),
        form.getlist("line_quantity"),
        form.getlist("line_unit_price"),
        form.getlist("line_unit"),
        form.getlist("line_hs_code"),
        form.getlist("line_packing"),
        form.getlist("line_image"),
        form.getlist("line_customization"),
        fillvalue="",
    ):
        raw.append(
            {
                "product_id": pid,
                "description": desc,
                "sku": sku,
                "quantity": qty,
                "unit_price": price,
                "unit": unit,
                "hs_code": hs,
                "packing": packing,
                "image": image,
                "customization": custom,
            }
        )
    return _build_lines(db, raw)


# ---- Pages ----

@router.get("/quotes")
def list_page(
    request: Request,
    q: str | None = None,
    opportunity_id: int | None = None,
    status: str = "",
    db: Session = Depends(get_db),
):
    if status not in QUOTE_STATUSES + ("expired",):
        status = ""
    pagination = paginate_query(
        _apply_filters(db, q, opportunity_id, status), request)
    status_counts = {
        key: db.query(Quote).filter(_status_condition(key)).count()
        for key in QUOTE_STATUSES + ("expired",)
    }
    quotes = pagination.items
    opps, companies = _opp_map(db)
    opp_map = {o.id: o for o in opps}
    return templates.TemplateResponse(
        request,
        "quotes/list.html",
        page_ctx(
            request,
            "quotes",
            quotes=quotes,
            pagination=pagination,
            opportunities=opps,
            opp_map=opp_map,
            companies=companies,
            days_left={quote.id: _days_left(quote) for quote in quotes},
            q=q or "",
            opportunity_id=opportunity_id or "",
            status=status,
            status_labels=QUOTE_STATUS_LABELS,
            status_counts=status_counts,
        ),
    )


@router.get("/quotes/new")
def new_page(
    request: Request,
    opportunity_id: int | None = None,
    company_id: int | None = None,
    person_id: int | None = None,
    db: Session = Depends(get_db),
):
    # Prefill from the profile rail (batch2): with only a customer
    # context, preselect that company's newest still-open deal so
    # the quote joins the pipeline; no open deal -> the form says
    # so instead of silently starting unlinked.
    prefill_company = db.get(Company, company_id) if company_id else None
    if prefill_company is None and person_id:
        from app.models import Person as _Person
        _person = db.get(_Person, person_id)
        if _person is not None and _person.company_id:
            prefill_company = db.get(Company, _person.company_id)
    if opportunity_id is None and prefill_company is not None:
        _open = (
            db.query(Opportunity)
            .filter(
                Opportunity.company_id == prefill_company.id,
                Opportunity.stage.notin_(
                    [OpportunityStage.WON, OpportunityStage.LOST]),
            )
            .order_by(Opportunity.updated_at.desc(), Opportunity.id.desc())
            .first()
        )
        if _open is not None:
            opportunity_id = _open.id
    opps, companies = _opp_map(db)
    products = db.query(Product).order_by(Product.name.asc()).all()
    return templates.TemplateResponse(
        request,
        "quotes/form.html",
        _form_ctx(
            request,
            db=db,
            quote=None,
            opportunities=opps,
            companies=companies,
            products=products,
            preselect_opportunity=opportunity_id or "",
            prefill_company=prefill_company,
            error="",
            suggested_number=_next_quote_number(db),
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
    template: str = Form("A"),
    lead_time: str = Form(""),
    port_of_loading: str = Form(""),
    destination_port: str = Form(""),
    shipping_method: str = Form(""),
    order_type: str = Form(""),
    setup_fee: str = Form(""),
    discount: str = Form(""),
    freight: str = Form(""),
    remarks: str = Form(""),
    terms_override: str = Form(""),
    show_images: str = Form(""),
    total_cartons: str = Form(""),
    total_gw_kg: str = Form(""),
    total_volume_cbm: str = Form(""),
    buyer_address: str = Form(""),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    opp_id = parse_int(opportunity_id)
    if db.query(Quote).filter(Quote.quote_number == quote_number.strip()).first():
        opps, companies = _opp_map(db)
        products = db.query(Product).order_by(Product.name.asc()).all()
        return _form_error(
            request,
            db=db,
            opportunities=opps,
            companies=companies,
            products=products,
            preselect_opportunity=opportunity_id,
            error=f"报价编号 {quote_number.strip()} 已存在",
        )
    trade_errors = validate_trade_fields(
        {
            "incoterms": incoterms.strip().upper()[:10],
            "shipping_method": shipping_method,
            "order_type": order_type,
        }
    )
    if trade_errors:
        opps, companies = _opp_map(db)
        products = db.query(Product).order_by(Product.name.asc()).all()
        return _form_error(
            request,
            db=db,
            opportunities=opps,
            companies=companies,
            products=products,
            preselect_opportunity=opportunity_id,
            error="；".join(trade_errors),
        )
    lines = await _parse_form_lines(request, db)
    line_err = _validate_lines(
        lines, parse_decimal(discount), parse_decimal(amount))
    if line_err:
        opps, companies = _opp_map(db)
        products = db.query(Product).order_by(Product.name.asc()).all()
        return _form_error(
            request, db=db, opportunities=opps, companies=companies,
            products=products, preselect_opportunity=opportunity_id,
            error=line_err)
    quote = Quote(
        opportunity_id=opp_id,
        owner_user_id=_owner_for(db, opp_id, current_user.id),
        quote_number=quote_number.strip(),
        amount=parse_decimal(amount),
        currency=(currency or "USD").strip().upper()[:3],
        valid_until=parse_date(valid_until),
        incoterms=incoterms.strip().upper()[:10],
        moq=parse_int(moq),
        payment_terms=payment_terms.strip(),
        file_url=file_url.strip(),
        notes=notes.strip(),
        **_quote_fields_from_payload({
            "template": template,
            "lead_time": lead_time,
            "port_of_loading": port_of_loading,
            "destination_port": destination_port,
            "shipping_method": shipping_method,
            "order_type": order_type,
            "setup_fee": setup_fee,
            "discount": discount,
            "freight": freight,
            "remarks": remarks,
            "terms_override": terms_override,
            "show_images": show_images,
            "total_cartons": total_cartons,
            "total_gw_kg": total_gw_kg,
            "total_volume_cbm": total_volume_cbm,
            "buyer_address": buyer_address,
        }),
    )
    db.add(quote)
    db.flush()
    for line in lines:
        line.quote_id = quote.id
        db.add(line)
    db.commit()
    return RedirectResponse(url=f"/quotes/{quote.id}", status_code=303)


@router.get("/q/{token}")
def public_quote_view(request: Request, token: str,
                      db: Session = Depends(get_db)):
    """Customer quote share link: records the view, shows a clean
    summary (no bank details, no internal notes)."""
    from app.services import funnel as _funnel

    quote = _funnel.record_quote_view(db, token)
    if quote is None:
        return Response("Quotation not found.", status_code=404,
                        media_type="text/plain")
    return templates.TemplateResponse(
        request, "quotes/public_view.html",
        {"quote": quote, "app_name": settings.app_name})


@router.get("/quotes/{quote_id}")
def detail_page(
    request: Request,
    quote_id: int,
    sent: str = "",
    error: str = "",
    db: Session = Depends(get_db),
):
    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    opps, companies = _opp_map(db)
    products = db.query(Product).order_by(Product.name.asc()).all()
    opp = db.get(Opportunity, quote.opportunity_id)
    company_name = companies.get(opp.company_id, "") if opp else ""
    docs = quote_documents(db, quote.id)
    from app.services import funnel as _funnel

    _funnel.ensure_quote_view_token(db, quote)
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
            today=date.today().isoformat(),
            proforma_invoices=docs["proforma_invoices"],
            sales_contracts=docs["sales_contracts"],
            quote_asset_groups=_quote_asset_groups(db, quote),
            asset_today=date.today(),
            sent=sent,
            error=error,
            status_labels=QUOTE_STATUS_LABELS,
            status_transitions=QUOTE_STATUS_TRANSITIONS.get(
                quote.status if quote.status in QUOTE_STATUSES else "draft",
                ()),
            **_send_context(db, quote),
        ),
    )


def _quote_pdf_bytes(db: Session, quote: Quote) -> bytes:
    """Branded quote PDF bytes (download + email attachment share this)."""
    opp = db.get(Opportunity, quote.opportunity_id) if quote.opportunity_id else None
    company_name = ""
    person_name = ""
    company_country = ""
    company_website = ""
    buyer_email = ""
    buyer_phone = ""
    if opp is not None:
        company = db.get(Company, opp.company_id)
        if company is not None:
            company_name = company.name
            company_country = company.country or ""
            company_website = company.website or ""
        if opp.person is not None:
            person_name = opp.person.name
            buyer_email = opp.person.email or ""
            buyer_phone = opp.person.phone or ""
    return build_quote_pdf(
        quote,
        company_name,
        person_name,
        settings,
        company_country=company_country,
        company_website=company_website,
        buyer_email=buyer_email,
        buyer_phone=buyer_phone,
        buyer_address=quote.buyer_address or "",
    )


def _send_context(db: Session, quote: Quote) -> dict:
    """Prefilled send-to-customer form values for the detail page."""
    accounts = (
        db.query(MailAccount)
        .filter(MailAccount.can_send == True)  # noqa: E712
        .order_by(MailAccount.id.asc())
        .all()
    )
    default_account = (
        next((a for a in accounts if a.email == settings.mail_default_from), None)
        or next((a for a in accounts if a.email == "sales@gnker.com"), None)
        or (accounts[0] if accounts else None)
    )
    opp = db.get(Opportunity, quote.opportunity_id) if quote.opportunity_id else None
    person = opp.person if opp is not None else None
    greeting = f"Dear {person.name}," if person and person.name else "Dear Sir/Madam,"
    total = (
        f"{quote.currency} {float(quote.total):,.2f}"
        if quote.total is not None
        else "as detailed in the attached quotation"
    )
    validity = (
        f", valid until {quote.valid_until.isoformat()}" if quote.valid_until else ""
    )
    body = (
        f"{greeting}\n\n"
        "Thank you for your inquiry. Please find attached our quotation "
        f"{quote.quote_number} (total {total}{validity}).\n\n"
        "Please let us know if you need any adjustment to quantity, "
        "configuration, or terms.\n\n"
        "Best regards"
    )
    return {
        "mail_accounts": accounts,
        "default_account_id": default_account.id if default_account else "",
        "send_to": (person.email if person and person.email else ""),
        "send_subject": f"Quotation {quote.quote_number} — GNKER",
        "send_body": body,
    }


@router.post("/quotes/{quote_id}/status")
def status_page(
    request: Request,
    quote_id: int,
    status: str = Form(...),
    db: Session = Depends(get_db),
):
    """Manual lifecycle move (batch4). Only transitions in
    QUOTE_STATUS_TRANSITIONS are accepted; expired is derived from
    valid_until and can never be set by hand."""
    from datetime import datetime
    from urllib.parse import quote as urlquote

    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    current = quote.status if quote.status in QUOTE_STATUSES else "draft"
    if status not in QUOTE_STATUS_TRANSITIONS.get(current, ()):
        return RedirectResponse(
            url=f"/quotes/{quote_id}?error="
                f"{urlquote(f'不能从「{QUOTE_STATUS_LABELS[current]}」直接改为「{QUOTE_STATUS_LABELS.get(status, status)}」')}",
            status_code=303)
    quote.status = status
    quote.status_at = datetime.utcnow()
    if status == "sent" and quote.sent_at is None:
        quote.sent_at = quote.status_at
    db.commit()
    log_audit(db, getattr(request.state, "user", None),
              "quote_status", "quote", quote.id,
              f"{quote.quote_number} {current} → {status}")
    return RedirectResponse(url=f"/quotes/{quote_id}", status_code=303)


@router.post("/quotes/{quote_id}/send-email")
def send_email_page(
    quote_id: int,
    account_id: str = Form(""),
    to: str = Form(""),
    subject: str = Form(""),
    body: str = Form(""),
    db: Session = Depends(get_db),
):
    """Email the quote PDF to the customer from the quote page.

    On success the linked deal advances to 报价已发 (forward only)
    and a dated send note is appended; the outgoing mail itself is
    stored by send_mail, so it lands on the company timeline.
    """
    from urllib.parse import quote as urlquote

    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    account = db.get(MailAccount, parse_int(account_id)) if parse_int(account_id) else None
    to_addrs = [a.strip() for a in to.replace(";", ",").split(",") if a.strip()]
    if account is None or not account.can_send:
        return RedirectResponse(
            url=f"/quotes/{quote_id}?error={urlquote('请选择可发送的邮箱账号')}",
            status_code=303,
        )
    if not to_addrs or any("@" not in a for a in to_addrs):
        return RedirectResponse(
            url=f"/quotes/{quote_id}?error={urlquote('收件人邮箱不正确')}",
            status_code=303,
        )
    try:
        pdf_bytes = _quote_pdf_bytes(db, quote)
        send_mail(
            db,
            account,
            to_addrs,
            [],
            subject.strip() or f"Quotation {quote.quote_number} — GNKER",
            body,
            quote_pdf=(f"quotation-{quote.quote_number}.pdf", pdf_bytes),
        )
    except Exception as exc:  # provider failure: report, change nothing
        db.rollback()
        return RedirectResponse(
            url=f"/quotes/{quote_id}?error={urlquote(f'发送失败：{exc}')}",
            status_code=303,
        )
    from datetime import datetime as _dt

    if quote.status in ("draft", "sent", "viewed", "", None):
        quote.status = "sent"
        quote.sent_at = _dt.utcnow()
        quote.status_at = quote.sent_at
        db.add(quote)
        db.commit()
    opp = db.get(Opportunity, quote.opportunity_id) if quote.opportunity_id else None
    if opp is not None:
        order = list(OpportunityStage)
        if opp.stage not in (OpportunityStage.WON, OpportunityStage.LOST) and (
            order.index(opp.stage) < order.index(OpportunityStage.QUOTE_SENT)
        ):
            opp.stage = OpportunityStage.QUOTE_SENT
        line = (
            f"{date.today().isoformat()} 已发送报价 {quote.quote_number} "
            f"至 {', '.join(to_addrs)}（{account.email}）"
        )
        opp.notes = (opp.notes.rstrip() + "\n" + line) if opp.notes.strip() else line
        db.commit()
    return RedirectResponse(url=f"/quotes/{quote_id}?sent=1", status_code=303)


@router.get("/quotes/{quote_id}/pdf")
def pdf_page(quote_id: int, db: Session = Depends(get_db)):
    """Download the quote as a branded PDF."""
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="not found")
    pdf_bytes = _quote_pdf_bytes(db, quote)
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
        _form_ctx(
            request,
            db=db,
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
    template: str = Form("A"),
    lead_time: str = Form(""),
    port_of_loading: str = Form(""),
    destination_port: str = Form(""),
    shipping_method: str = Form(""),
    order_type: str = Form(""),
    setup_fee: str = Form(""),
    discount: str = Form(""),
    freight: str = Form(""),
    remarks: str = Form(""),
    terms_override: str = Form(""),
    show_images: str = Form(""),
    total_cartons: str = Form(""),
    total_gw_kg: str = Form(""),
    total_volume_cbm: str = Form(""),
    buyer_address: str = Form(""),
    db: Session = Depends(get_db),
):
    quote = db.get(Quote, quote_id)
    if quote is None:
        return RedirectResponse(url="/quotes", status_code=303)
    dup = (
        db.query(Quote)
        .filter(Quote.quote_number == quote_number.strip(),
                Quote.id != quote_id)
        .first()
    )
    if dup is not None:
        opps, companies = _opp_map(db)
        products = db.query(Product).order_by(Product.name.asc()).all()
        return _form_error(
            request, db=db, quote=quote, opportunities=opps,
            companies=companies, products=products,
            preselect_opportunity=quote.opportunity_id,
            error=f"报价编号 {quote_number.strip()} 已存在")
    new_lines = await _parse_form_lines(request, db)
    line_err = _validate_lines(
        new_lines, parse_decimal(discount), parse_decimal(amount))
    if line_err:
        opps, companies = _opp_map(db)
        products = db.query(Product).order_by(Product.name.asc()).all()
        return _form_error(
            request, db=db, quote=quote, opportunities=opps,
            companies=companies, products=products,
            preselect_opportunity=quote.opportunity_id, error=line_err)
    trade_errors = validate_trade_fields(
        {
            "incoterms": incoterms.strip().upper()[:10],
            "shipping_method": shipping_method,
            "order_type": order_type,
        },
        current={
            "incoterms": quote.incoterms,
            "shipping_method": quote.shipping_method,
            "order_type": quote.order_type,
        },
    )
    if trade_errors:
        opps, companies = _opp_map(db)
        products = db.query(Product).order_by(Product.name.asc()).all()
        return _form_error(
            request,
            db=db,
            quote=quote,
            opportunities=opps,
            companies=companies,
            products=products,
            preselect_opportunity=quote.opportunity_id,
            error="；".join(trade_errors),
        )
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
    for key, value in _quote_fields_from_payload({
        "template": template,
        "lead_time": lead_time,
        "port_of_loading": port_of_loading,
        "destination_port": destination_port,
        "shipping_method": shipping_method,
        "order_type": order_type,
        "setup_fee": setup_fee,
        "discount": discount,
        "freight": freight,
        "remarks": remarks,
        "terms_override": terms_override,
        "show_images": show_images,
        "total_cartons": total_cartons,
        "total_gw_kg": total_gw_kg,
        "total_volume_cbm": total_volume_cbm,
        "buyer_address": buyer_address,
    }).items():
        setattr(quote, key, value)
    for old in list(quote.lines):
        db.delete(old)
    for line in new_lines:
        line.quote_id = quote.id
        db.add(line)
    db.commit()
    return RedirectResponse(url=f"/quotes/{quote.id}", status_code=303)


@router.post("/quotes/{quote_id}/delete")
def delete_page(quote_id: int, db: Session = Depends(get_db),
                current_user=Depends(get_current_user)):
    quote = db.get(Quote, quote_id)
    if quote is not None:
        number = quote.quote_number
        db.delete(quote)
        db.commit()
        log_audit(db, current_user, "delete", "quote", quote_id, number)
    return RedirectResponse(url="/quotes", status_code=303)


@router.post("/quotes/{quote_id}/lines")
def add_line_page(
    quote_id: int,
    product_id: str = Form(""),
    description: str = Form(""),
    quantity: str = Form("1"),
    unit_price: str = Form(""),
    unit: str = Form(""),
    hs_code: str = Form(""),
    packing: str = Form(""),
    image: str = Form(""),
    customization: str = Form(""),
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
                "unit": unit,
                "hs_code": hs_code,
                "packing": packing,
                "image": image,
                "customization": customization,
            }
        ],
    )
    err = _validate_lines(lines)
    if err:
        from urllib.parse import quote as _uq
        return RedirectResponse(
            url=f"/quotes/{quote.id}?error={_uq(err)}", status_code=303)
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
def api_create(payload: dict, db: Session = Depends(get_db),
               current_user=Depends(get_current_user)):
    if not (payload.get("quote_number") or "").strip():
        raise HTTPException(status_code=400, detail="quote_number is required")
    if (
        db.query(Quote)
        .filter(Quote.quote_number == payload["quote_number"].strip())
        .first()
    ):
        raise HTTPException(status_code=400, detail="quote_number already exists")
    lines = _build_lines(db, payload.get("lines") or [])
    fields = _quote_fields_from_payload(payload)
    err = _validate_lines(lines, fields.get("discount"),
                          parse_decimal(payload.get("amount")))
    if err:
        raise HTTPException(status_code=400, detail=err)
    quote = Quote(
        opportunity_id=parse_int(payload.get("opportunity_id")),
        owner_user_id=_owner_for(
            db, parse_int(payload.get("opportunity_id")), current_user.id),
        quote_number=payload["quote_number"].strip(),
        amount=parse_decimal(payload.get("amount")),
        currency=(payload.get("currency") or "USD").strip().upper()[:3],
        valid_until=parse_date(payload.get("valid_until")),
        incoterms=(payload.get("incoterms") or "").strip().upper()[:10],
        moq=parse_int(payload.get("moq")),
        payment_terms=(payload.get("payment_terms") or "").strip(),
        file_url=(payload.get("file_url") or "").strip(),
        notes=(payload.get("notes") or "").strip(),
        **fields,
    )
    db.add(quote)
    db.flush()
    for line in lines:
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
    if "quote_number" in payload:
        number = (payload["quote_number"] or "").strip()
        dup = (db.query(Quote)
               .filter(Quote.quote_number == number, Quote.id != quote_id)
               .first())
        if dup is not None:
            raise HTTPException(
                status_code=400, detail=f"报价编号 {number} 已存在")
    if "lines" in payload or "discount" in payload:
        _lines = (_build_lines(db, payload.get("lines") or [])
                  if "lines" in payload else list(quote.lines))
        _disc = (parse_decimal(payload.get("discount"))
                 if "discount" in payload else quote.discount)
        _amt = (parse_decimal(payload.get("amount"))
                if "amount" in payload else quote.amount)
        err = _validate_lines(_lines, _disc, _amt)
        if err:
            raise HTTPException(status_code=400, detail=err)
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
    _new_fields = {
        "template", "lead_time", "port_of_loading", "destination_port",
        "shipping_method", "order_type", "setup_fee", "discount", "freight",
        "remarks", "terms_override", "buyer_address", "show_images",
        "total_cartons", "total_gw_kg", "total_volume_cbm",
    }
    if _new_fields & payload.keys():
        # Partial update: only overwrite the new fields the caller sent.
        fields = _quote_fields_from_payload(payload)
        for key in _new_fields & payload.keys():
            setattr(quote, key, fields[key])
    if "lines" in payload:
        for old in list(quote.lines):
            db.delete(old)
        for line in _build_lines(db, payload.get("lines") or []):
            line.quote_id = quote.id
            db.add(line)
    db.commit()
    return _serialize(quote)


@router.delete("/api/quotes/{quote_id}")
def api_delete(quote_id: int, db: Session = Depends(get_db),
               current_user=Depends(get_current_user)):
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="not found")
    number = quote.quote_number
    db.delete(quote)
    db.commit()
    log_audit(db, current_user, "delete", "quote", quote_id, number)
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
    err = _validate_lines(lines)
    if err:
        raise HTTPException(status_code=400, detail=err)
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
        "unit": line.unit,
        "hs_code": line.hs_code,
        "packing": line.packing,
        "image": line.image,
        "customization": line.customization,
    }


@router.delete("/api/quotes/{quote_id}/lines/{line_id}")
def api_delete_line(quote_id: int, line_id: int, db: Session = Depends(get_db)):
    line = db.get(QuoteLineItem, line_id)
    if line is None or line.quote_id != quote_id:
        raise HTTPException(status_code=404, detail="not found")
    db.delete(line)
    db.commit()
    return {"deleted": line_id}
