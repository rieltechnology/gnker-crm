"""Reviewed auto-quote service （审核报价）.

Flow: website form -> quote_requests row (pending) -> owner approves ->
price tier found ? quote generated + PDF emailed (+ WhatsApp notice
inside the 24h window) : draft quote + holding email + owner task.

Hard rule: prices come ONLY from owner-maintained price_tiers. An
empty/missing tier means NO automatic price — never invent one, never
fall back to Product.default_price.
"""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    Company,
    MailAccount,
    Note,
    Opportunity,
    Person,
    Product,
    Quote,
    QuoteLineItem,
    Task,
    WhatsappAccount,
    WhatsappMessage,
)
from app.models.mail import MessageDirection
from app.models.note import NoteType
from app.models.opportunity import OpportunityStage
from app.models.quote_request import (
    STATUS_APPROVED,
    ExactModel,
    STATUS_PENDING,
    STATUS_QUOTED,
    STATUS_REJECTED,
    PriceTier,
    QuoteRequest,
)
from app.services import whatsapp_api
from app.services.mail_send import send_mail
from app.services.pipeline import _next_quote_number
from app.services.quote_pdf import build_quote_pdf
from app.services.whatsapp_sync import (
    access_token,
    touch_conversation_outbound,
    window_status,
)

QUOTE_VALIDITY_DAYS = 15
DEDUP_DAYS = 7

FREE_MAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk",
    "hotmail.com", "outlook.com", "live.com", "msn.com", "aol.com",
    "icloud.com", "me.com", "protonmail.com", "proton.me", "gmx.com",
    "gmx.de", "web.de", "mail.com", "yandex.com", "qq.com", "163.com",
    "126.com", "sina.com", "foxmail.com",
}

# Words that suggest the requester may be a competitor / reseller of
# the same category rather than a buyer. Hint only, never auto-reject.
COMPETITOR_HINT_WORDS = (
    "presenter", "clicker", "remote control", "all in one",
    "all-in-one", "computer factory", "electronics factory",
)

# Canonical exact models (19, verified against gnker.com product pages
# 2026-12-22; same list as the owner price-table template). AIO series
# share one page slug, so the series slug must NEVER price a request:
# prime-slim-27 must not match a prime-slim-24 (or prime-slim) tier.
# (exact_slug, display_name, series_slug, series_name)
DEFAULT_EXACT_MODELS = [
    ("k400", "K400", "k400", "Presentation Remotes"),
    ("k500", "K500", "k500", "Presentation Remotes"),
    ("k801", "K801", "k801", "Presentation Remotes"),
    ("rf039", "RF039", "rf039", "Presentation Remotes"),
    ("prime-slim-24", "Prime Slim 24", "prime-slim", "Prime Slim"),
    ("prime-slim-27", "Prime Slim 27", "prime-slim", "Prime Slim"),
    ("prime-studio-24", "Prime Studio 24", "prime-studio", "Prime Studio"),
    ("prime-studio-27", "Prime Studio 27", "prime-studio", "Prime Studio"),
    ("prime-pro-24", "Prime Pro 24", "prime-pro", "Prime Pro"),
    ("prime-pro-27", "Prime Pro 27", "prime-pro", "Prime Pro"),
    ("core-24", "Core 24", "core", "Core"),
    ("core-27", "Core 27", "core", "Core"),
    ("core-30", "Core 30", "core", "Core"),
    ("core-home-22", "Core Home 22", "core-home", "Core Home"),
    ("core-home-24", "Core Home 24", "core-home", "Core Home"),
    ("core-business-22", "Core Business 22", "core-business", "Core Business"),
    ("core-business-24", "Core Business 24", "core-business", "Core Business"),
    ("go-22", "Go 22", "go", "Go"),
    ("go-24", "Go 24", "go", "Go"),
]

EXACT_MISMATCH_HINT = "型号未精确匹配：批准后待定价，不会自动发价"


def _norm_slug(value: str) -> str:
    return (value or "").strip().lower()


def ensure_exact_models(db: Session) -> list[ExactModel]:
    """Seed the 19 default exact models once (idempotent)."""
    existing = db.query(ExactModel).all()
    if existing:
        return existing
    rows = [
        ExactModel(
            exact_slug=slug, display_name=name,
            series_slug=series, series_name=series_name,
            is_active=True, sort_order=i,
        )
        for i, (slug, name, series, series_name)
        in enumerate(DEFAULT_EXACT_MODELS)
    ]
    db.add_all(rows)
    db.commit()
    return rows


def list_exact_models(db: Session, active_only: bool = True) -> list[ExactModel]:
    ensure_exact_models(db)
    query = db.query(ExactModel)
    if active_only:
        query = query.filter(ExactModel.is_active == True)  # noqa: E712
    return query.order_by(
        ExactModel.sort_order.asc(), ExactModel.exact_slug.asc()
    ).all()


def series_slugs(db: Session) -> set[str]:
    """Series page slugs that are NOT exact models (never priceable)."""
    models = list_exact_models(db, active_only=False)
    exact = {_norm_slug(m.exact_slug) for m in models}
    return {
        _norm_slug(m.series_slug) for m in models
        if _norm_slug(m.series_slug) and _norm_slug(m.series_slug) not in exact
    }


def resolve_exact_model(
    db: Session, slug: str, name: str = ""
) -> ExactModel | None:
    """Exact model by exact slug, or by exact display name. A series
    slug (prime-slim) or series name (Prime Slim) resolves to None."""
    models = list_exact_models(db)
    slug_n = _norm_slug(slug)
    if slug_n:
        for model in models:
            if _norm_slug(model.exact_slug) == slug_n:
                return model
        return None
    name_n = (name or "").strip().lower()
    if name_n:
        for model in models:
            if (model.display_name or "").strip().lower() == name_n:
                return model
    return None


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def find_product(db: Session, slug: str, name: str) -> Product | None:
    """Catalogue link for an EXACT model only.

    Never match on Product.wp_slug: AIO sizes share one series page
    slug, so a wp_slug hit would silently pick the wrong size. Link by
    exact-model product_id, exact SKU, or exact display name only.
    """
    model = resolve_exact_model(db, slug, name)
    if model is None:
        return None
    if model.product_id:
        product = db.get(Product, model.product_id)
        if product is not None:
            return product
    return (
        db.query(Product)
        .filter(
            (func.lower(Product.sku) == model.exact_slug.lower())
            | (func.lower(Product.name) == model.display_name.lower())
        )
        .first()
    )


def compute_hints(db: Session, req: QuoteRequest) -> list[str]:
    """Review hints for the owner. Never blocks or auto-rejects."""
    hints: list[str] = []
    domain = (req.email or "").rsplit("@", 1)[-1].lower()
    if domain in FREE_MAIL_DOMAINS:
        hints.append(f"免费邮箱域名（{domain}），非公司邮箱")
    repeat = (
        db.query(func.count(QuoteRequest.id))
        .filter(
            func.lower(QuoteRequest.email) == (req.email or "").lower(),
            QuoteRequest.id != (req.id or 0),
        )
        .scalar()
        or 0
    )
    if repeat:
        hints.append(f"该邮箱此前提交过 {repeat} 次报价申请")
    text = f"{req.company_name} {domain}".lower()
    if any(word in text for word in COMPETITOR_HINT_WORDS):
        hints.append("公司名/域名含同类产品词，疑似同行套价，请核实")
    product = db.get(Product, req.product_id) if req.product_id else None
    if product is not None and product.moq and req.quantity:
        if req.quantity < product.moq:
            hints.append(
                f"数量 {req.quantity} 低于产品 MOQ {product.moq}"
            )
    if resolve_exact_model(db, req.product_slug, req.product_name) is None:
        hints.append(EXACT_MISMATCH_HINT)
    if not req.whatsapp:
        hints.append("未留 WhatsApp")
    if not req.company_name:
        hints.append("未填公司名")
    return hints


def find_duplicate(db: Session, email: str, product_key: str) -> QuoteRequest | None:
    """Same email + same product within DEDUP_DAYS (not rejected)."""
    since = datetime.utcnow() - timedelta(days=DEDUP_DAYS)
    rows = (
        db.query(QuoteRequest)
        .filter(
            func.lower(QuoteRequest.email) == (email or "").lower(),
            QuoteRequest.created_at >= since,
            QuoteRequest.status != STATUS_REJECTED,
        )
        .order_by(QuoteRequest.id.desc())
        .all()
    )
    key = (product_key or "").strip().lower()
    for row in rows:
        row_key = (row.product_slug or row.product_name or "").strip().lower()
        if key and row_key == key:
            return row
    return None


def create_request(db: Session, data: dict) -> tuple[QuoteRequest, bool]:
    """Create request + company/person/opportunity. Returns (row, is_dup)."""
    model = resolve_exact_model(
        db, data.get("product_slug", ""), data.get("product_name", "")
    )
    if model is not None:
        # Canonicalize to the exact model so dedup/pricing key on it.
        data = dict(data)
        data["product_slug"] = model.exact_slug
        if not data.get("product_name"):
            data["product_name"] = model.display_name
    product = find_product(
        db, data.get("product_slug", ""), data.get("product_name", "")
    )
    product_key = data.get("product_slug") or data.get("product_name") or ""
    dup = find_duplicate(db, data.get("email", ""), product_key)
    if dup is not None:
        return dup, True

    company_name = data.get("company_name") or data.get("contact_name") or ""
    email_lower = (data.get("email") or "").lower()
    person = (
        db.query(Person).filter(func.lower(Person.email) == email_lower).first()
        if email_lower
        else None
    )
    company = person.company if person is not None else None
    if company is None and company_name:
        company = (
            db.query(Company)
            .filter(func.lower(Company.name) == company_name.lower())
            .first()
        )
    if company is None:
        company = Company(
            name=company_name or "未知公司",
            country=data.get("country", ""),
            source="网站报价申请",
            website=data.get("source_page", ""),
        )
        db.add(company)
        db.flush()
    else:
        if not company.country:
            company.country = data.get("country", "")
    if person is None:
        person = Person(
            company_id=company.id,
            name=data.get("contact_name") or company_name,
            email=data.get("email", ""),
            phone=data.get("whatsapp", ""),
        )
        db.add(person)
        db.flush()
    elif data.get("whatsapp") and not person.phone:
        person.phone = data["whatsapp"]

    from app.services.attribution import parse_utm, stamp

    if stamp(person, parse_utm(data, data.get("source_page", ""))):
        db.add(person)
    product_label = (
        data.get("product_name")
        or (product.name if product else "")
        or data.get("product_slug")
        or "产品"
    )
    opportunity = Opportunity(
        company_id=company.id,
        person_id=person.id,
        title=f"报价申请 - {product_label} - {company_name}",
        stage=OpportunityStage.INQUIRY,
        source="网站报价申请",
        notes=(
            f"产品：{product_label}\n数量：{data.get('quantity') or '—'}\n"
            f"定制：{data.get('customization_notes') or '—'}\n"
            f"来源页面：{data.get('source_page') or '—'}"
        ),
    )
    db.add(opportunity)
    db.flush()

    req = QuoteRequest(
        company_id=company.id,
        person_id=person.id,
        opportunity_id=opportunity.id,
        product_id=product.id if product else None,
        company_name=company_name,
        country=data.get("country", ""),
        contact_name=data.get("contact_name", ""),
        email=data.get("email", ""),
        whatsapp=data.get("whatsapp", ""),
        product_slug=data.get("product_slug", ""),
        product_name=product_label if data.get("product_name") or product else "",
        quantity=data.get("quantity"),
        customization_notes=data.get("customization_notes", ""),
        source_page=data.get("source_page", ""),
        status=STATUS_PENDING,
    )
    db.add(req)
    db.flush()
    from app.services.permissions import pick_assignee
    _assignee = pick_assignee(db, data.get("country", ""))
    if _assignee:
        req.owner_user_id = _assignee
        opportunity.owner_user_id = _assignee
        if not company.owner_user_id:
            company.owner_user_id = _assignee
        if not person.owner_user_id:
            person.owner_user_id = _assignee
    req.hints = "\n".join(compute_hints(db, req))
    db.add(
        Note(
            company_id=company.id,
            person_id=person.id,
            opportunity_id=opportunity.id,
            type=NoteType.NOTE,
            content=(
                "【网站报价申请·待审核】\n"
                f"联系人：{req.contact_name}\n公司：{company_name}\n"
                f"邮箱：{req.email}\nWhatsApp：{req.whatsapp or '—'}\n"
                f"国家：{req.country}\n产品：{product_label}\n"
                f"数量：{req.quantity or '—'}\n"
                f"定制：{req.customization_notes or '—'}"
            ),
        )
    )
    db.add(
        Task(
            title=f"审核报价申请：{company_name}（{product_label}）",
            due_date=date.today(),
            related_type="opportunity",
            related_id=opportunity.id,
            notes="[quote-request:auto] 网站报价申请待审核，批准后自动报价。",
        )
    )
    db.commit()
    db.refresh(req)
    return req, False


def find_price_tier(db: Session, req: QuoteRequest) -> PriceTier | None:
    """Best tier for the EXACT model + quantity, or None.

    Lookup is by exact-model slug only — never by product_id (catalogue
    products can be series-shared) and never by series slug. A series
    slug (prime-slim), an unknown model, or another size's tier
    (prime-slim-24 for a prime-slim-27 request) can never match.
    No tier = no auto price.
    """
    if not req.quantity:
        return None
    model = resolve_exact_model(db, req.product_slug, req.product_name)
    if model is None:
        return None
    tiers = (
        db.query(PriceTier)
        .filter(
            PriceTier.is_active == True,  # noqa: E712
            PriceTier.min_qty <= req.quantity,
            func.lower(PriceTier.product_slug) == model.exact_slug.lower(),
        )
        .all()
    )
    if not tiers:
        return None
    return max(tiers, key=lambda t: (t.min_qty, t.id))


def exact_match_status(db: Session, req: QuoteRequest) -> str:
    """Human-readable exact-match state for the review detail page."""
    model = resolve_exact_model(db, req.product_slug, req.product_name)
    if model is None:
        return EXACT_MISMATCH_HINT
    return f"型号已精确匹配：{model.display_name}（{model.exact_slug}）"


def _sales_account(db: Session) -> MailAccount | None:
    accounts = (
        db.query(MailAccount)
        .filter(MailAccount.can_send == True)  # noqa: E712
        .order_by(MailAccount.id.asc())
        .all()
    )
    return (
        next((a for a in accounts if a.email == "sales@gnker.com"), None)
        or next(
            (a for a in accounts if a.email == settings.mail_default_from),
            None,
        )
        or (accounts[0] if accounts else None)
    )


def _send_email(db, req, subject, body, quote_pdf=None) -> str:
    account = _sales_account(db)
    if account is None:
        return "failed: no sendable mail account"
    if not req.email or "@" not in req.email:
        return "failed: no customer email"
    try:
        send_mail(
            db, account, [req.email], [], subject, body,
            quote_pdf=quote_pdf,
        )
        return f"sent from {account.email}"
    except Exception as exc:  # provider failure: record, never crash review
        db.rollback()
        return f"failed: {exc}"[:255]


def _whatsapp_notice(db: Session, req: QuoteRequest, text: str) -> str:
    """Template-free notice only inside the 24h window; else skip+log."""
    wa_id = _digits(req.whatsapp)
    if not wa_id:
        return "skipped: no WhatsApp number"
    account = (
        db.query(WhatsappAccount)
        .filter(WhatsappAccount.is_active == True)  # noqa: E712
        .order_by(WhatsappAccount.id.asc())
        .first()
    )
    if account is None:
        return "skipped: no active WhatsApp account"
    open_, _until = window_status(db, account.id, wa_id)
    if not open_:
        return "skipped: 24h window closed"
    token = access_token(account)
    if not token:
        return "skipped: no WhatsApp token"
    try:
        wamid = whatsapp_api.send_text(
            account.phone_number_id, token, wa_id, text
        )
    except Exception as exc:
        return f"failed: {exc}"[:255]
    db.add(
        WhatsappMessage(
            account_id=account.id,
            provider_id=wamid,
            direction=MessageDirection.OUTGOING,
            wa_id=wa_id,
            body_text=text,
            msg_type="text",
            category="service",
            status="sent",
            company_id=req.company_id,
            person_id=req.person_id,
        )
    )
    db.commit()
    touch_conversation_outbound(db, account.id, wa_id)
    return "sent"


def _make_quote(db: Session, req: QuoteRequest, tier: PriceTier | None) -> Quote:
    product = db.get(Product, req.product_id) if req.product_id else None
    quantity = req.quantity or 1
    remarks_parts = []
    if tier is not None and tier.oem_note:
        remarks_parts.append(tier.oem_note)
    if req.customization_notes:
        remarks_parts.append(
            f"Customization requested: {req.customization_notes}"
        )
    quote = Quote(
        opportunity_id=req.opportunity_id,
        quote_number=_next_quote_number(db),
        currency=(tier.currency if tier else "USD"),
        valid_until=date.today() + timedelta(days=QUOTE_VALIDITY_DAYS),
        moq=product.moq if product else None,
        remarks="\n".join(remarks_parts),
        notes=(
            "Auto-generated after review of website quote request "
            f"#{req.id}."
            if tier is not None
            else f"Draft from approved quote request #{req.id} — "
            "price to be filled by owner (no price tier on file)."
        ),
    )
    db.add(quote)
    db.flush()
    unit_price = Decimal(str(tier.unit_price)) if tier is not None else None
    db.add(
        QuoteLineItem(
            quote_id=quote.id,
            product_id=req.product_id,
            description=req.product_label,
            quantity=quantity,
            unit_price=unit_price,
            amount=(
                Decimal(quantity) * unit_price
                if unit_price is not None
                else None
            ),
            unit=(product.unit if product else "pc"),
            sku=(product.sku if product else req.product_slug),
            customization=req.customization_notes,
        )
    )
    db.flush()
    return quote


def _quote_pdf(db: Session, req: QuoteRequest, quote: Quote) -> bytes:
    company = db.get(Company, req.company_id) if req.company_id else None
    return build_quote_pdf(
        quote,
        company.name if company else req.company_name,
        req.contact_name,
        settings,
        company_country=req.country,
        buyer_email=req.email,
        buyer_phone=req.whatsapp,
    )


def approve_request(
    db: Session, req: QuoteRequest, reviewer_id: int | None, note: str = ""
) -> QuoteRequest:
    if req.status != STATUS_PENDING:
        return req
    req.review_note = note or req.review_note
    req.reviewed_by_id = reviewer_id
    req.reviewed_at = datetime.utcnow()
    tier = find_price_tier(db, req)
    quote = _make_quote(db, req, tier)
    req.quote_id = quote.id
    opp = (
        db.get(Opportunity, req.opportunity_id) if req.opportunity_id else None
    )
    greeting = f"Dear {req.contact_name}," if req.contact_name else "Dear Sir/Madam,"
    if tier is not None:
        req.status = STATUS_QUOTED
        if opp is not None and opp.stage not in (
            OpportunityStage.WON, OpportunityStage.LOST,
        ):
            order = list(OpportunityStage)
            if order.index(opp.stage) < order.index(
                OpportunityStage.QUOTE_SENT
            ):
                opp.stage = OpportunityStage.QUOTE_SENT
        db.commit()
        total = (
            f"{quote.currency} {float(quote.total):,.2f}"
            if quote.total is not None
            else "as detailed in the attached quotation"
        )
        body = (
            f"{greeting}\n\nThank you for your quote request. "
            "After review, please find attached our quotation "
            f"{quote.quote_number} for {req.product_label} "
            f"(total {total}, valid until "
            f"{quote.valid_until.isoformat()}).\n\n"
            "Please let us know if you need any adjustment to quantity, "
            "configuration, or terms.\n\nBest regards,\nGNKER Sales"
        )
        req.email_status = _send_email(
            db, req,
            f"Quotation {quote.quote_number} — GNKER",
            body,
            quote_pdf=(
                f"quotation-{quote.quote_number}.pdf",
                _quote_pdf(db, req, quote),
            ),
        )
        req.whatsapp_status = _whatsapp_notice(
            db, req,
            f"Hello, your GNKER quotation {quote.quote_number} for "
            f"{req.product_label} has been sent to {req.email}. "
            f"It is valid until {quote.valid_until.isoformat()}.",
        )
    else:
        # No price on file: approve, hold, draft for owner. NO price sent.
        req.status = STATUS_APPROVED
        db.add(
            Task(
                title=f"报价申请已批准待定价：{req.company_name}",
                due_date=date.today(),
                related_type="opportunity",
                related_id=req.opportunity_id,
                notes=(
                    f"[quote-request:approved] 申请 #{req.id} 已批准，"
                    + (
                        "型号未精确匹配，"
                        if resolve_exact_model(
                            db, req.product_slug, req.product_name
                        ) is None
                        else "无价格表条目，"
                    )
                    + f"草稿报价 {quote.quote_number} "
                    "待老板填价后发送。客户已收到准备中邮件。"
                ),
            )
        )
        db.commit()
        body = (
            f"{greeting}\n\nThank you for your quote request for "
            f"{req.product_label}. Your request has been approved and "
            "our quotation is being prepared. We will send it to this "
            "email address shortly.\n\nBest regards,\nGNKER Sales"
        )
        req.email_status = _send_email(
            db, req, "Your GNKER quote request is approved", body
        )
        req.whatsapp_status = "skipped: no price tier, holding email only"
    db.commit()
    db.refresh(req)
    return req


def reject_request(
    db: Session,
    req: QuoteRequest,
    reviewer_id: int | None,
    note: str = "",
    send_decline: bool = False,
) -> QuoteRequest:
    if req.status != STATUS_PENDING:
        return req
    req.status = STATUS_REJECTED
    req.review_note = note or req.review_note
    req.reviewed_by_id = reviewer_id
    req.reviewed_at = datetime.utcnow()
    db.commit()
    if send_decline:
        greeting = (
            f"Dear {req.contact_name},"
            if req.contact_name
            else "Dear Sir/Madam,"
        )
        body = (
            f"{greeting}\n\nThank you for your interest in "
            f"{req.product_label}. After review, we are unable to "
            "provide a quotation for this request at the moment. "
            "Please contact us if your requirements change.\n\n"
            "Best regards,\nGNKER Sales"
        )
        req.email_status = _send_email(
            db, req, "Your GNKER quote request", body
        )
    else:
        req.email_status = "skipped: decline email not requested"
    req.whatsapp_status = "skipped: rejected"
    db.commit()
    db.refresh(req)
    return req


def pending_count(db: Session) -> int:
    return (
        db.query(func.count(QuoteRequest.id))
        .filter(QuoteRequest.status == STATUS_PENDING)
        .scalar()
        or 0
    )


def _slugify_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def derive_exact_slug(name: str, wp_slug: str) -> str | None:
    """Exact slug from product name + page slug, or None if unsure.

    Confident only when the name slug equals the page slug (single
    model page, e.g. K400/k400) or extends it with a size number
    (Prime Slim 27 on prime-slim -> prime-slim-27). Anything else is
    NOT guessed; it goes to the pending-confirmation list.
    """
    name_slug = _slugify_name(name)
    page = _norm_slug(wp_slug)
    if not name_slug or not page:
        return None
    if name_slug == page:
        return name_slug
    if name_slug.startswith(page + "-"):
        suffix = name_slug[len(page) + 1:]
        if suffix.isdigit():
            return name_slug
    return None


def sync_exact_models(db: Session, items: list[dict]) -> dict:
    """Registry auto-sync from the hourly product catalogue sync.

    New products with a confidently derivable exact slug enter the
    registry active (so they appear in the quote-form dropdown and
    price template automatically). Underivable ones land in the
    pending list for one-click owner confirmation — never guessed.
    Products no longer listed are marked delisted/inactive; their
    price tiers are kept, never deleted.
    """
    ensure_exact_models(db)
    models = { _norm_slug(m.exact_slug): m
               for m in db.query(ExactModel).all() }
    seen_skus: set[str] = set()
    added = pending = delisted = reactivated = 0
    max_order = max([m.sort_order for m in models.values()], default=0)
    for item in items:
        sku = (item.get("sku") or "").strip()
        if sku:
            seen_skus.add(sku.upper())
        name = (item.get("name") or "").strip()
        page = _norm_slug(item.get("wp_slug") or "")
        exact = derive_exact_slug(name, page)
        product = (
            db.query(Product).filter(Product.sku == sku).first()
            if sku else None
        )
        if exact is None:
            # Pending candidate keyed by name slug; owner confirms.
            key = _slugify_name(name)
            if key and key not in models and key not in series_slugs(db):
                max_order += 1
                row = ExactModel(
                    exact_slug=key, display_name=name,
                    series_slug=page, series_name=name,
                    product_id=product.id if product else None,
                    is_active=False, source="auto-pending",
                    sort_order=max_order,
                )
                db.add(row)
                models[key] = row
                pending += 1
            continue
        row = models.get(exact)
        if row is None:
            max_order += 1
            row = ExactModel(
                exact_slug=exact, display_name=name,
                series_slug=page,
                series_name=(name.rsplit(" ", 1)[0]
                             if exact != page else name),
                product_id=product.id if product else None,
                is_active=True, source="auto", sort_order=max_order,
            )
            db.add(row)
            models[exact] = row
            added += 1
        else:
            if product is not None and not row.product_id:
                row.product_id = product.id
            if row.source == "auto-delisted" and not row.is_active:
                row.is_active = True
                row.source = "auto"
                reactivated += 1
    # Delisted: registry model whose catalogue product exists but was
    # not in this fetch. Keep tiers; just stop matching.
    for row in list(models.values()):
        if not row.is_active or row.source not in ("auto", "seed"):
            continue
        product = None
        if row.product_id:
            product = db.get(Product, row.product_id)
        if product is None:
            product = (
                db.query(Product)
                .filter(func.lower(Product.sku) == row.exact_slug.lower())
                .first()
            )
        if product is None or not (product.wp_slug or "").strip():
            continue
        if product.sku.upper() not in seen_skus:
            row.is_active = False
            row.source = "auto-delisted"
            delisted += 1
    db.commit()
    return {"added": added, "pending": pending,
            "delisted": delisted, "reactivated": reactivated}


def pending_exact_models(db: Session) -> list[ExactModel]:
    ensure_exact_models(db)
    return (
        db.query(ExactModel)
        .filter(ExactModel.source == "auto-pending")
        .order_by(ExactModel.sort_order.asc())
        .all()
    )
