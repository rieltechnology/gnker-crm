"""Proforma invoices + sales contracts: generation from quotes.

Both documents are **frozen snapshots**: at generation time the
quote's buyer, lines, commercial terms, amounts and (for the PI) the
seller's bank details are copied into the snapshot JSON column, and
the PDF renders from that snapshot — never from the live quote. A
later edit to the quote does not change an already-issued PI or
contract.

Numbering (per calendar year, allocated from ``DocSequence``):
``PI-2026-001`` for proforma invoices, ``GNKER-2026-001`` for sales
contracts. Allocation takes the sequence row with SELECT ... FOR
UPDATE inside the same transaction that inserts the document; the
number column's unique constraint is the backstop and the create
functions retry on IntegrityError.

The PI reuses the template-A quote renderer
(``app.services.quote_pdf.build_quote_pdf``) with the document
overrides (title PROFORMA INVOICE, PI No., PI date, PI number as the
seal watermark), so its buyer block, items table, cost summary, bank
block and composite seal block are identical to template A — only the
fifth terms clause is PI-specific (the template-A clause talks about
issuing a PI "upon order confirmation", which would be self-referential
on the PI itself).
"""

import json
import logging
from datetime import date, datetime
from types import SimpleNamespace

from sqlalchemy.exc import IntegrityError

from app.models import DocSequence, ProformaInvoice, Quote, SalesContract
from app.services.contract_pdf import build_contract_pdf, render_default_clauses
from app.services.quote_pdf import _default_terms, build_quote_pdf

logger = logging.getLogger(__name__)

# PI-specific replacement for template A's clause 5 ("Order
# Confirmation"), which would be self-referential on a PI.
_PI_CLAUSE_5 = (
    "**Order Confirmation**: This Proforma Invoice is issued upon order "
    "confirmation. The Buyer shall arrange payment per the stated "
    "Payment Terms and Bank Details; production lead time commences "
    "upon receipt of the deposit."
)


def _f(value):
    """A Decimal/float as a plain JSON float (None stays None)."""
    return float(value) if value is not None else None


def resolve_buyer(db, quote) -> dict:
    """Buyer block for a quote: company via the opportunity, contact
    person via the opportunity's person, address from the quote."""
    from app.models import Company, Opportunity

    buyer = {
        "company": "",
        "person": "",
        "email": "",
        "phone": "",
        "address": (quote.buyer_address or "").strip(),
        "country": "",
        "website": "",
    }
    opp = (
        db.get(Opportunity, quote.opportunity_id) if quote.opportunity_id else None
    )
    if opp is None:
        return buyer
    company = db.get(Company, opp.company_id)
    if company is not None:
        buyer["company"] = company.name or ""
        buyer["country"] = company.country or ""
        buyer["website"] = company.website or ""
    if opp.person is not None:
        buyer["person"] = opp.person.name or ""
        buyer["email"] = opp.person.email or ""
        buyer["phone"] = opp.person.phone or ""
    return buyer


def snapshot_quote(db, quote, settings, *, include_bank: bool = True) -> dict:
    """Freeze a quote's content into a plain dict (JSON-able).

    Line SKUs are resolved the same way the quote PDF does
    (handwritten value wins, else the linked product's SKU), so the
    snapshot never needs the product catalogue again.
    """
    lines = []
    for line in (quote.lines or []):
        product = getattr(line, "product", None)
        sku = (line.sku or "").strip()
        if not sku and product is not None:
            sku = (product.sku or "").strip()
        unit = (line.unit or "").strip()
        if not unit and product is not None:
            unit = (product.unit or "").strip()
        # The stored amount is normally kept in sync on write, but a
        # row written outside the API can carry NULL — fall back to
        # quantity x unit_price so the frozen document matches the
        # line the user saw, instead of silently totalling $0.00.
        amount = _f(line.amount)
        if amount is None and line.quantity and line.unit_price is not None:
            amount = float(line.quantity) * float(line.unit_price)
        lines.append(
            {
                "sku": sku,
                "description": line.description or "",
                "hs_code": (line.hs_code or "").strip(),
                "packing": (line.packing or "").strip(),
                "unit": unit,
                "quantity": int(line.quantity or 0),
                "unit_price": _f(line.unit_price),
                "amount": amount,
                "image": (line.image or "").strip(),
                "customization": (line.customization or "").strip(),
            }
        )
    snap = {
        "quote_number": quote.quote_number,
        "currency": (quote.currency or "USD").strip().upper() or "USD",
        "buyer": resolve_buyer(db, quote),
        "incoterms": (quote.incoterms or "").strip(),
        "payment_terms": (quote.payment_terms or "").strip(),
        "lead_time": (quote.lead_time or "").strip(),
        "port_of_loading": (quote.port_of_loading or "").strip(),
        "destination_port": (quote.destination_port or "").strip(),
        "moq": quote.moq,
        "shipping_method": (quote.shipping_method or "").strip(),
        "order_type": (quote.order_type or "").strip(),
        "lines": lines,
        "header_amount": _f(quote.amount),
        "setup_fee": _f(quote.setup_fee),
        "discount": _f(quote.discount),
        "freight": _f(quote.freight),
        "remarks": (quote.remarks or "").strip(),
        "notes": (quote.notes or "").strip(),
        "terms_override": (quote.terms_override or "").strip(),
        "show_images": bool(quote.show_images),
        "total_cartons": quote.total_cartons,
        "total_gw_kg": _f(quote.total_gw_kg),
        "total_volume_cbm": _f(quote.total_volume_cbm),
        "valid_until": quote.valid_until.isoformat() if quote.valid_until else None,
        "seller": {
            "name": getattr(settings, "company_name", "") or "",
            "email": getattr(settings, "company_email", "") or "",
            "phone": getattr(settings, "company_phone", "") or "",
            "website": getattr(settings, "company_website", "") or "",
            "address": getattr(settings, "company_address", "") or "",
        },
    }
    if include_bank:
        snap["bank"] = {
            "name": getattr(settings, "bank_name", "") or "",
            "beneficiary": getattr(settings, "bank_beneficiary", "") or "",
            "account": getattr(settings, "bank_account", "") or "",
            "swift": getattr(settings, "bank_swift", "") or "",
            "currency": getattr(settings, "bank_currency", "") or "",
            "address": getattr(settings, "bank_address", "") or "",
        }
    return snap


def _allocate_number(db, kind: str, prefix: str) -> str:
    """Next per-year number for ``kind`` ("PI" / "CONTRACT").

    The sequence advance is committed on its own, before the document
    is inserted: if the document insert then fails (duplicate number),
    the retry allocates a fresh number instead of the same one again.
    A failed document therefore leaves a gap in the numbering — the
    same behaviour as a database sequence. The row is locked with
    SELECT ... FOR UPDATE while it is read, so two concurrent
    generates serialize on it.
    """
    year = date.today().year
    row = (
        db.query(DocSequence)
        .filter_by(kind=kind, year=year)
        .with_for_update()
        .first()
    )
    if row is None:
        row = DocSequence(kind=kind, year=year, last_no=0)
        db.add(row)
    row.last_no += 1
    number = row.last_no
    db.commit()
    return f"{prefix}-{year}-{number:03d}"


def _create_with_retry(db, make):
    """Run ``make(number)`` (allocate + insert + commit), retrying on a
    duplicate number. ``make`` receives the allocated number and must
    return the new row."""
    last_error = None
    for _ in range(5):
        try:
            return make()
        except IntegrityError as exc:
            db.rollback()
            last_error = exc
            logger.warning("Document number collision, retrying: %s", exc)
    raise last_error


def validate_quote_for_document(db, quote) -> list[str]:
    """Pre-generation guard: buyer, line items, positive total.

    Returns Chinese error strings; empty list means generation may
    proceed. A PI/contract with no buyer, no lines or a zero total
    is a document that must never be issued.
    """
    errors = []
    buyer = resolve_buyer(db, quote)
    if not (buyer.get("company") or "").strip():
        errors.append("报价单未关联买家公司（请先关联商机），不能生成单据")
    lines = list(quote.lines or [])
    if not lines:
        errors.append("报价单没有明细行，不能生成单据")
    # Effective total with the snapshot's NULL-amount fallback
    # (quantity x unit_price), so a legacy row is not read as $0.
    subtotal = 0.0
    for line in lines:
        if line.amount is not None:
            subtotal += float(line.amount)
        elif line.quantity and line.unit_price is not None:
            subtotal += float(line.quantity) * float(line.unit_price)
    total = subtotal
    if quote.setup_fee:
        total += float(quote.setup_fee)
    if quote.discount:
        total -= float(quote.discount)
    if quote.freight:
        total += float(quote.freight)
    if total <= 0:
        errors.append("报价总金额必须大于 0，不能生成单据")
    return errors


def _document_owner(db, quote, creator_id):
    """Inherit the opportunity owner, else quote owner, else creator."""
    if quote.opportunity_id:
        from app.models import Opportunity

        opp = (db.query(Opportunity)
               .execution_options(skip_ownership_filter=True)
               .filter(Opportunity.id == quote.opportunity_id).first())
        if opp is not None and opp.owner_user_id:
            return opp.owner_user_id
    return quote.owner_user_id or creator_id


def create_proforma_invoice(db, quote, settings,
                            creator_id: int | None = None) -> ProformaInvoice:
    """Issue a PI from a quote (frozen snapshot, next PI number)."""
    errors = validate_quote_for_document(db, quote)
    if errors:
        raise ValueError("；".join(errors))
    snap = snapshot_quote(db, quote, settings, include_bank=True)

    def _make():
        number = _allocate_number(db, "PI", "PI")
        pi = ProformaInvoice(
            pi_number=number,
            quote_id=quote.id,
            opportunity_id=quote.opportunity_id,
            owner_user_id=_document_owner(db, quote, creator_id),
            snapshot=json.dumps(snap, ensure_ascii=False),
        )
        db.add(pi)
        db.commit()
        db.refresh(pi)
        return pi

    return _create_with_retry(db, _make)


def create_sales_contract(db, quote, settings, sign_date=None,
                          creator_id: int | None = None) -> SalesContract:
    """Issue a sales contract from a quote.

    ``sign_date`` defaults to today (the user asked for the signing
    date to auto-generate to the current day); it is editable at
    generation time. The bilingual clause list is rendered from the
    quote's payment terms and frozen into the snapshot.
    """
    errors = validate_quote_for_document(db, quote)
    if errors:
        raise ValueError("；".join(errors))
    if sign_date is None:
        sign_date = date.today()
    snap = snapshot_quote(db, quote, settings, include_bank=False)
    snap["sign_date"] = sign_date.isoformat()
    snap["sign_place"] = "Hong Kong"
    snap["clauses"] = render_default_clauses(snap)

    def _make():
        number = _allocate_number(db, "CONTRACT", "GNKER")
        contract = SalesContract(
            contract_number=number,
            quote_id=quote.id,
            opportunity_id=quote.opportunity_id,
            owner_user_id=_document_owner(db, quote, creator_id),
            sign_date=sign_date,
            snapshot=json.dumps(snap, ensure_ascii=False),
        )
        db.add(contract)
        db.commit()
        db.refresh(contract)
        return contract

    return _create_with_retry(db, _make)


# ---- PDF rendering from frozen snapshots ----


def _quote_adapter(snap: dict, number: str, created_at):
    """A quote-shaped object over a snapshot, for build_quote_pdf.

    The renderer reads the same attributes it reads from a Quote:
    template, currency, commercial terms, lines (with .product=None —
    SKUs/units were already resolved at snapshot time), subtotal /
    grand_total / amount, and the dual-template fields.
    """
    lines = []
    for item in snap.get("lines") or []:
        lines.append(
            SimpleNamespace(
                description=item.get("description") or "",
                quantity=int(item.get("quantity") or 0),
                unit_price=item.get("unit_price"),
                amount=item.get("amount"),
                unit=item.get("unit") or "",
                hs_code=item.get("hs_code") or "",
                sku=item.get("sku") or "",
                packing=item.get("packing") or "",
                image=item.get("image") or "",
                customization=item.get("customization") or "",
                product=None,
            )
        )
    if lines:
        subtotal = sum(float(line.amount or 0) for line in lines)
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
    valid_until = None
    if snap.get("valid_until"):
        try:
            valid_until = date.fromisoformat(snap["valid_until"])
        except ValueError:
            valid_until = None
    return SimpleNamespace(
        quote_number=number,
        template="A",
        currency=snap.get("currency") or "USD",
        incoterms=snap.get("incoterms") or "",
        payment_terms=snap.get("payment_terms") or "",
        lead_time=snap.get("lead_time") or "",
        port_of_loading=snap.get("port_of_loading") or "",
        destination_port=snap.get("destination_port") or "",
        moq=snap.get("moq"),
        shipping_method=snap.get("shipping_method") or "",
        order_type=snap.get("order_type") or "",
        setup_fee=snap.get("setup_fee"),
        discount=snap.get("discount"),
        freight=snap.get("freight"),
        remarks=snap.get("remarks") or "",
        notes=snap.get("notes") or "",
        terms_override=snap.get("terms_override") or "",
        show_images=bool(snap.get("show_images")),
        total_cartons=snap.get("total_cartons"),
        total_gw_kg=snap.get("total_gw_kg"),
        total_volume_cbm=snap.get("total_volume_cbm"),
        valid_until=valid_until,
        created_at=created_at,
        amount=snap.get("header_amount"),
        total=subtotal,
        subtotal=subtotal,
        grand_total=grand_total,
        lines=lines,
    )


def _snapshot_settings(settings, snap: dict):
    """Settings for the PI renderer: seller + bank from the snapshot
    (frozen), everything else from the live settings."""
    bank = snap.get("bank") or {}
    seller = snap.get("seller") or {}
    return SimpleNamespace(
        company_name=seller.get("name") or getattr(settings, "company_name", ""),
        company_email=seller.get("email") or getattr(settings, "company_email", ""),
        company_phone=seller.get("phone") or getattr(settings, "company_phone", ""),
        company_website=seller.get("website")
        or getattr(settings, "company_website", ""),
        company_address=seller.get("address")
        or getattr(settings, "company_address", ""),
        company_shenzhen_address="",
        company_seal_path=getattr(settings, "company_seal_path", ""),
        uploads_dir=getattr(settings, "uploads_dir", ""),
        bank_name=bank.get("name") or "",
        bank_beneficiary=bank.get("beneficiary") or "",
        bank_account=bank.get("account") or "",
        bank_swift=bank.get("swift") or "",
        bank_currency=bank.get("currency") or "",
        bank_address=bank.get("address") or "",
    )


def proforma_invoice_pdf(pi: ProformaInvoice, settings) -> bytes:
    """Render an issued PI as a PDF (template A, from the snapshot)."""
    snap = pi.data
    # Template A's clause 5 talks about issuing a PI "upon order
    # confirmation" — self-referential on the PI itself, so it is
    # replaced; clauses 1-4 are identical to template A. A per-order
    # terms override on the quote (if any) still wins, as on quotes.
    if not (snap.get("terms_override") or "").strip():
        terms = _default_terms("A")[:4] + [_PI_CLAUSE_5]
        snap = dict(snap)
        snap["terms_override"] = "\n".join(terms)
    adapter = _quote_adapter(snap, pi.pi_number, pi.created_at)
    buyer = snap.get("buyer") or {}
    return build_quote_pdf(
        adapter,
        buyer.get("company", ""),
        buyer.get("person", ""),
        _snapshot_settings(settings, snap),
        company_country=buyer.get("country", ""),
        company_website=buyer.get("website", ""),
        buyer_email=buyer.get("email", ""),
        buyer_phone=buyer.get("phone", ""),
        buyer_address=buyer.get("address", ""),
        doc_title="PROFORMA INVOICE",
        doc_label="PI No.",
        doc_number=pi.pi_number,
        doc_date=pi.created_at,
        doc_date_label="PI Date",
    )


def sales_contract_pdf(contract: SalesContract, settings) -> bytes:
    """Render an issued sales contract as a PDF (from the snapshot)."""
    return build_contract_pdf(contract, settings)


def quote_documents(db, quote_id: int) -> dict:
    """PIs + contracts already issued from one quote (newest first)."""
    return {
        "proforma_invoices": (
            db.query(ProformaInvoice)
            .filter_by(quote_id=quote_id)
            .order_by(ProformaInvoice.id.desc())
            .all()
        ),
        "sales_contracts": (
            db.query(SalesContract)
            .filter_by(quote_id=quote_id)
            .order_by(SalesContract.id.desc())
            .all()
        ),
    }
