"""Reviewed auto-quote （审核报价） — API intake + review queue + price tables.

Public: POST /api/quote-requests (token like website-inquiry, rate
limited, honeypot, origin allowlist). Workbench: /quote-requests queue
with approve/reject; /settings/price-tables (admin only) maintains the
quantity-tier prices. Empty price table = no automatic prices, ever.
"""

import csv
import io
import time
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import case
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Product, User
from app.models.quote_request import (
    STATUS_LABELS,
    ExactModel,
    STATUS_PENDING,
    PriceTier,
    QuoteRequest,
)
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query, parse_decimal, parse_int
from app.routers.inquiries import _client_ip, _origin_allowed, _payload, _short
from app.services import quote_requests as qr_service
from app.services.api_tokens import verify_token
from app.services.auth import get_admin_user, get_current_user
from app.services.profile_rail import build_profile_rail

router = APIRouter(tags=["quote-requests"])

RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_MAX = 10
_rate_buckets: dict[str, list[float]] = {}


def _rate_limited(ip: str) -> bool:
    now = time.monotonic()
    hits = [
        t for t in _rate_buckets.get(ip, [])
        if t > now - RATE_LIMIT_WINDOW_SECONDS
    ]
    if len(hits) >= RATE_LIMIT_MAX:
        _rate_buckets[ip] = hits
        return True
    hits.append(now)
    _rate_buckets[ip] = hits
    return False


@router.post("/api/quote-requests", status_code=201)
async def create_quote_request(request: Request, db: Session = Depends(get_db)):
    token = verify_token(db, request.headers.get("x-api-token"))
    if token is None:
        return JSONResponse(
            {"error": "invalid or missing API token"}, status_code=401
        )
    ip = _client_ip(request)
    if _rate_limited(ip):
        return JSONResponse(
            {"error": "too many requests, please try again later"},
            status_code=429,
        )
    if not _origin_allowed(request):
        return JSONResponse({"error": "origin not allowed"}, status_code=403)
    data = await _payload(request)
    if str(data.get("_honey") or "").strip():
        return JSONResponse({"error": "invalid submission"}, status_code=400)
    clean = {
        "company_name": _short(
            data.get("company") or data.get("company_name"), 255
        ),
        "country": _short(data.get("country"), 100),
        "contact_name": _short(
            data.get("name") or data.get("contact_name"), 255
        ),
        "email": _short(data.get("email"), 255),
        "whatsapp": _short(
            data.get("whatsapp") or data.get("phone"), 50
        ),
        "product_slug": _short(
            data.get("product_slug") or data.get("product"), 255
        ),
        "product_name": _short(data.get("product_name"), 255),
        "customization_notes": _short(
            data.get("customization") or data.get("customization_notes")
            or data.get("message"),
            10000,
        ),
        "source_page": _short(
            data.get("source_page") or data.get("sourceWebsite"), 500
        ),
    }
    quantity = parse_int(data.get("quantity"))
    clean["quantity"] = quantity if quantity and quantity > 0 else None
    missing = []
    if not clean["contact_name"]:
        missing.append("name")
    if not clean["email"] or "@" not in clean["email"]:
        missing.append("email")
    if not clean["product_slug"] and not clean["product_name"]:
        missing.append("product")
    if missing:
        return JSONResponse(
            {"error": "missing required field(s)", "fields": missing},
            status_code=400,
        )
    # A slug that is really a display name (contains spaces) is a name.
    if clean["product_slug"] and " " in clean["product_slug"] \
            and not clean["product_name"]:
        clean["product_name"] = clean["product_slug"]
        clean["product_slug"] = ""
    req, is_dup = qr_service.create_request(db, clean)
    return {
        "quoteRequestId": req.id,
        "status": req.status,
        "duplicate": is_dup,
        "message": (
            "Thank you. Your request has been received and will be "
            "reviewed; approved requests receive a quotation automatically."
        ),
    }


# ---- Review queue ----

@router.get("/quote-requests")
def queue_page(
    request: Request,
    status: str = "",
    msg: str = "",
    db: Session = Depends(get_db),
):
    query = db.query(QuoteRequest)
    if status in STATUS_LABELS:
        query = query.filter(QuoteRequest.status == status)
    pending_first = case(
        (QuoteRequest.status == STATUS_PENDING, 0), else_=1
    )
    query = query.order_by(
        pending_first, QuoteRequest.created_at.desc(), QuoteRequest.id.desc()
    )
    pagination = paginate_query(query, request)
    counts = {
        s: db.query(QuoteRequest).filter(QuoteRequest.status == s).count()
        for s in STATUS_LABELS
    }
    return templates.TemplateResponse(
        request,
        "quote_requests/list.html",
        page_ctx(
            request, "quote_requests",
            requests=pagination.items,
            pagination=pagination,
            status=status,
            counts=counts,
            status_labels=STATUS_LABELS,
            price_tier_count=db.query(PriceTier).count(),
            msg=msg,
        ),
    )


@router.get("/quote-requests/{request_id}")
def detail_page(
    request: Request,
    request_id: int,
    msg: str = "",
    db: Session = Depends(get_db),
):
    req = db.get(QuoteRequest, request_id)
    if req is None:
        return RedirectResponse(url="/quote-requests", status_code=303)
    tier = qr_service.find_price_tier(db, req)
    return templates.TemplateResponse(
        request,
        "quote_requests/detail.html",
        page_ctx(
            request, "quote_requests",
            req=req,
            tier=tier,
            exact_status=qr_service.exact_match_status(db, req),
            profile_rail=build_profile_rail(
                db, req.company_id, req.person_id,
                phone_hint=req.whatsapp,
            ),
            rail_next=f"/quote-requests/{req.id}",
            msg=msg,
        ),
    )


@router.post("/quote-requests/{request_id}/approve")
def approve_page(
    request_id: int,
    review_note: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    req = db.get(QuoteRequest, request_id)
    if req is None:
        return RedirectResponse(url="/quote-requests", status_code=303)
    qr_service.approve_request(db, req, user.id, review_note.strip())
    # Generated quote inherits the opportunity/request owner, else
    # the reviewer — never left unassigned in the pool.
    if req.quote_id:
        from app.models import Opportunity as _Opp, Quote as _Quote

        quote = db.get(_Quote, req.quote_id)
        if quote is not None and not quote.owner_user_id:
            opp = (db.get(_Opp, req.opportunity_id)
                   if req.opportunity_id else None)
            quote.owner_user_id = (
                (opp.owner_user_id if opp else None)
                or req.owner_user_id or user.id)
            db.commit()
    return RedirectResponse(
        url=f"/quote-requests/{req.id}?msg=已处理：{req.status_label}",
        status_code=303,
    )


@router.post("/quote-requests/{request_id}/resend-email")
def resend_email_page(
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """重发报价邮件 after a failed send (detail page entry point).

    Only for requests whose recorded email_status is a failure;
    re-sends the same quotation (with PDF) or holding email that
    approval originally tried to send, and records the new status.
    """
    from app.models import Quote
    from app.models.quote_request import STATUS_APPROVED, STATUS_QUOTED
    from app.services.permissions import log_audit

    req = db.get(QuoteRequest, request_id)
    if req is None:
        return RedirectResponse(url="/quote-requests", status_code=303)
    if not (req.email_status or "").startswith("failed"):
        return RedirectResponse(
            url=f"/quote-requests/{req.id}?msg=邮件未失败，无需重发",
            status_code=303)
    greeting = f"Dear {req.contact_name}," if req.contact_name else "Dear Sir/Madam,"
    if req.status == STATUS_QUOTED and req.quote_id:
        quote = db.get(Quote, req.quote_id)
        if quote is None:
            return RedirectResponse(
                url=f"/quote-requests/{req.id}?msg=报价单不存在，无法重发",
                status_code=303)
        total = (
            f"{quote.currency} {float(quote.total):,.2f}"
            if quote.total is not None
            else "as detailed in the attached quotation"
        )
        validity = (
            f", valid until {quote.valid_until.isoformat()}"
            if quote.valid_until else "")
        body = (
            f"{greeting}\n\nThank you for your quote request. "
            "After review, please find attached our quotation "
            f"{quote.quote_number} for {req.product_label} "
            f"(total {total}{validity}).\n\n"
            "Please let us know if you need any adjustment to quantity, "
            "configuration, or terms.\n\nBest regards,\nGNKER Sales"
        )
        req.email_status = qr_service._send_email(
            db, req, f"Quotation {quote.quote_number} — GNKER", body,
            quote_pdf=(f"quotation-{quote.quote_number}.pdf",
                       qr_service._quote_pdf(db, req, quote)),
        )
    elif req.status == STATUS_APPROVED:
        body = (
            f"{greeting}\n\nThank you for your quote request for "
            f"{req.product_label}. Your request has been approved and "
            "our quotation is being prepared. We will send it to this "
            "email address shortly.\n\nBest regards,\nGNKER Sales"
        )
        req.email_status = qr_service._send_email(
            db, req, "Your GNKER quote request is approved", body)
    else:
        return RedirectResponse(
            url=f"/quote-requests/{req.id}?msg=当前状态不能重发报价邮件",
            status_code=303)
    db.commit()
    log_audit(db, user, "resend_email", "quote_request", req.id,
              req.email_status)
    msg = "报价邮件已重发" if not req.email_status.startswith("failed") \
        else f"重发仍失败：{req.email_status}"
    return RedirectResponse(
        url=f"/quote-requests/{req.id}?msg={msg}", status_code=303)


@router.post("/quote-requests/{request_id}/reject")
def reject_page(
    request_id: int,
    review_note: str = Form(""),
    send_decline: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    req = db.get(QuoteRequest, request_id)
    if req is None:
        return RedirectResponse(url="/quote-requests", status_code=303)
    qr_service.reject_request(
        db, req, user.id, review_note.strip(),
        send_decline=send_decline in ("on", "true", "1", "yes"),
    )
    return RedirectResponse(
        url=f"/quote-requests/{req.id}?msg=已拒绝", status_code=303
    )


# ---- Price tables (admin/owner only) ----

@router.get("/settings/price-tables")
def price_tables_page(
    request: Request,
    msg: str = "",
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    tiers = (
        db.query(PriceTier)
        .order_by(
            PriceTier.product_slug.asc(), PriceTier.product_name.asc(),
            PriceTier.min_qty.asc(),
        )
        .all()
    )
    products = db.query(Product).order_by(Product.name.asc()).all()
    models = qr_service.list_exact_models(db, active_only=False)
    return templates.TemplateResponse(
        request,
        "settings/price_tables.html",
        page_ctx(
            request, "price_tables",
            tiers=tiers, products=products, models=models, msg=msg,
            pending_models=qr_service.pending_exact_models(db),
        ),
    )


def _tier_from_values(db, product_id, product_slug, product_name,
                      min_qty, unit_price, currency, oem_note):
    """Build a tier only for a registered EXACT model.

    Series slugs (prime-slim) and unknown slugs return None so they can
    never enter the price table and cross-price another size.
    """
    model = qr_service.resolve_exact_model(db, product_slug, product_name)
    if model is None:
        return None
    price = parse_decimal(unit_price)
    qty = parse_int(min_qty)
    if price is None or price < 0 or not qty or qty < 1:
        return None
    product = qr_service.find_product(db, model.exact_slug, model.display_name)
    return PriceTier(
        product_id=product.id if product else None,
        product_slug=model.exact_slug,
        product_name=model.display_name,
        min_qty=qty,
        unit_price=price,
        currency=(currency or "USD").strip().upper()[:3] or "USD",
        oem_note=(oem_note or "").strip(),
        is_active=True,
    )


@router.post("/settings/price-tables/new")
def price_tier_new(
    product_id: str = Form(""),
    product_slug: str = Form(""),
    product_name: str = Form(""),
    min_qty: str = Form(""),
    unit_price: str = Form(""),
    currency: str = Form("USD"),
    oem_note: str = Form(""),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    tier = _tier_from_values(
        db, parse_int(product_id), product_slug, product_name,
        min_qty, unit_price, currency, oem_note,
    )
    if tier is None:
        return RedirectResponse(
            url="/settings/price-tables?msg=型号未精确匹配或数量/单价不正确，未保存（系列 slug 不能定价）",
            status_code=303,
        )
    db.add(tier)
    db.commit()
    from app.services.permissions import log_audit
    log_audit(db, _admin, "price_change", "price_tier", tier.id,
              f"{tier.product_slug} x{tier.min_qty} {tier.currency} {tier.unit_price}")
    return RedirectResponse(
        url="/settings/price-tables?msg=已添加价格档", status_code=303
    )


@router.post("/settings/price-tables/{tier_id}/delete")
def price_tier_delete(
    tier_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    tier = db.get(PriceTier, tier_id)
    if tier is not None:
        detail = (f"{tier.product_slug} x{tier.min_qty} "
                  f"{tier.currency} {tier.unit_price}")
        db.delete(tier)
        db.commit()
        from app.services.permissions import log_audit
        log_audit(db, _admin, "price_delete", "price_tier", tier_id, detail)
    return RedirectResponse(
        url="/settings/price-tables?msg=已删除", status_code=303
    )


@router.post("/settings/price-tables/import")
async def price_tiers_import(
    csv_text: str = Form(""),
    csv_file: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    """CSV columns: product_slug,product_name,min_qty,unit_price,
    currency,oem_note (header row optional, names matched loosely)."""
    text = csv_text or ""
    if csv_file is not None and csv_file.filename:
        raw = await csv_file.read()
        text = raw.decode("utf-8-sig", errors="replace")
    added = skipped = 0
    rejected: list[str] = []
    rows = list(csv.reader(io.StringIO(text.strip())))
    for row in rows:
        if not row or not any(c.strip() for c in row):
            continue
        cells = [c.strip() for c in row]
        if cells[0].startswith("#"):
            continue  # template instruction/example lines
        if cells[0].lower() in ("product_slug", "slug", "sku", "product"):
            continue  # header
        while len(cells) < 6:
            cells.append("")
        slug, name, min_qty, unit_price, currency, oem_note = cells[:6]
        try:
            Decimal(unit_price)
        except (InvalidOperation, ValueError):
            skipped += 1
            continue
        if qr_service.resolve_exact_model(db, slug, name) is None:
            skipped += 1
            rejected.append(slug or name or "?")
            continue
        tier = _tier_from_values(
            db, None, slug, name, min_qty, unit_price,
            currency or "USD", oem_note,
        )
        if tier is None:
            skipped += 1
            continue
        db.add(tier)
        added += 1
    db.commit()
    from app.services.permissions import log_audit
    log_audit(db, _admin, "price_import", "price_tier", None,
              f"added={added} skipped={skipped} "
              f"rejected={','.join(rejected[:20])}")
    msg = f"CSV 导入完成：新增 {added} 档，跳过 {skipped} 行"
    if rejected:
        shown = "、".join(rejected[:8])
        msg += f"；型号未精确匹配已拒绝：{shown}"
        if len(rejected) > 8:
            msg += f" 等 {len(rejected)} 行"
    return RedirectResponse(
        url=f"/settings/price-tables?msg={msg}",
        status_code=303,
    )


@router.post("/settings/price-tables/models/new")
def exact_model_new(
    exact_slug: str = Form(""),
    display_name: str = Form(""),
    series_slug: str = Form(""),
    series_name: str = Form(""),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    """Owner adds an exact model row to the registry."""
    import re as _re

    slug = (exact_slug or "").strip().lower()
    if not _re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug) or not display_name.strip():
        return RedirectResponse(
            url="/settings/price-tables?msg=型号 slug 格式或名称不正确，未保存",
            status_code=303,
        )
    if slug in qr_service.series_slugs(db):
        return RedirectResponse(
            url="/settings/price-tables?msg=这是系列 slug，不能登记为 exact 型号",
            status_code=303,
        )
    if qr_service.resolve_exact_model(db, slug) is not None:
        return RedirectResponse(
            url="/settings/price-tables?msg=该 exact 型号已存在",
            status_code=303,
        )
    models = qr_service.list_exact_models(db, active_only=False)
    db.add(ExactModel(
        exact_slug=slug,
        display_name=display_name.strip(),
        series_slug=(series_slug or slug).strip().lower(),
        series_name=(series_name or display_name).strip(),
        is_active=True, source="owner",
        sort_order=max([m.sort_order for m in models], default=0) + 1,
    ))
    db.commit()
    return RedirectResponse(
        url="/settings/price-tables?msg=已添加 exact 型号", status_code=303
    )


@router.post("/settings/price-tables/models/{model_id}/delete")
def exact_model_delete(
    model_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    """Deactivate an exact model: it stops matching immediately."""
    qr_service.ensure_exact_models(db)
    model = db.get(ExactModel, model_id)
    if model is not None:
        model.is_active = False
        model.source = "owner-inactive"
        db.commit()
    return RedirectResponse(
        url="/settings/price-tables?msg=已停用该 exact 型号", status_code=303
    )


@router.get("/settings/price-tables/template.csv")
def price_template_download(
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    """CSV template generated from the exact-model registry.

    One row per active exact model (MOQ 10 prefilled, USD price blank),
    existing tiers carried in so the owner can edit prices in place.
    Fill unit_price and upload on the same page to import.
    """
    models = qr_service.list_exact_models(db)
    tiers = (
        db.query(PriceTier)
        .filter(PriceTier.is_active == True)  # noqa: E712
        .order_by(PriceTier.min_qty.asc())
        .all()
    )
    by_slug: dict[str, list[PriceTier]] = {}
    for tier in tiers:
        by_slug.setdefault((tier.product_slug or "").lower(), []).append(tier)
    out = io.StringIO()
    out.write("# GNKER 审核报价价格表模板：只填 unit_price（USD 单价）；"
              "留空行导入时自动跳过，不会生成 0 元档。\n")
    out.write("# 分档示例：复制该型号行改 min_qty，如 "
              "prime-slim-27,Prime Slim 27,100,350.00,USD,Logo included\n")
    out.write("# product_slug 是 exact 型号，不要改成系列 slug（如 prime-slim）。\n")
    writer = csv.writer(out)
    writer.writerow(["product_slug", "product_name", "min_qty",
                     "unit_price", "currency", "oem_note"])
    for model in models:
        rows = by_slug.get(model.exact_slug.lower()) or []
        if rows:
            for tier in rows:
                writer.writerow([model.exact_slug, model.display_name,
                                 tier.min_qty, f"{float(tier.unit_price):.2f}",
                                 tier.currency, tier.oem_note or ""])
        else:
            writer.writerow([model.exact_slug, model.display_name,
                             10, "", "USD", ""])
    return PlainTextResponse(
        content="\ufeff" + out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 'attachment; filename="gnker-price-table-template.csv"'},
    )


@router.post("/settings/price-tables/models/{model_id}/confirm")
def exact_model_confirm(
    model_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    """One-click confirm a pending auto-detected exact model."""
    qr_service.ensure_exact_models(db)
    model = db.get(ExactModel, model_id)
    if model is not None and model.source == "auto-pending":
        model.is_active = True
        model.source = "auto"
        db.commit()
    return RedirectResponse(
        url="/settings/price-tables?msg=已确认 exact 型号", status_code=303
    )


@router.post("/settings/price-tables/models/{model_id}/reject")
def exact_model_reject(
    model_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    qr_service.ensure_exact_models(db)
    model = db.get(ExactModel, model_id)
    if model is not None and model.source == "auto-pending":
        db.delete(model)
        db.commit()
    return RedirectResponse(
        url="/settings/price-tables?msg=已忽略待确认型号", status_code=303
    )


@router.get("/api/quote-models")
def quote_models_api(db: Session = Depends(get_db)):
    """Public exact-model list for the website quote form dropdown.

    Model names/slugs only — never prices. New registry models appear
    here automatically after the hourly product sync.
    """
    groups: dict[str, list[dict]] = {}
    for model in qr_service.list_exact_models(db):
        groups.setdefault(model.series_name or model.display_name, []).append(
            {"slug": model.exact_slug, "name": model.display_name}
        )
    return {"groups": [{"series": k, "models": v}
                        for k, v in groups.items()]}
