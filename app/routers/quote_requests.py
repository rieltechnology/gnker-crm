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
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import case
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Product, User
from app.models.quote_request import (
    STATUS_LABELS,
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
    return RedirectResponse(
        url=f"/quote-requests/{req.id}?msg=已处理：{req.status_label}",
        status_code=303,
    )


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
    return templates.TemplateResponse(
        request,
        "settings/price_tables.html",
        page_ctx(
            request, "price_tables",
            tiers=tiers, products=products, msg=msg,
        ),
    )


def _tier_from_values(db, product_id, product_slug, product_name,
                      min_qty, unit_price, currency, oem_note):
    product = db.get(Product, product_id) if product_id else None
    if product is None and (product_slug or product_name):
        product = qr_service.find_product(db, product_slug, product_name)
    price = parse_decimal(unit_price)
    qty = parse_int(min_qty)
    if price is None or price < 0 or not qty or qty < 1:
        return None
    return PriceTier(
        product_id=product.id if product else None,
        product_slug=(product_slug or (product.wp_slug if product else "")
                      or (product.sku if product else "")).strip(),
        product_name=(product_name or (product.name if product else "")).strip(),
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
            url="/settings/price-tables?msg=数量或单价不正确，未保存",
            status_code=303,
        )
    db.add(tier)
    db.commit()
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
        db.delete(tier)
        db.commit()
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
    rows = list(csv.reader(io.StringIO(text.strip())))
    for row in rows:
        if not row or not any(c.strip() for c in row):
            continue
        cells = [c.strip() for c in row]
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
    return RedirectResponse(
        url=f"/settings/price-tables?msg=CSV 导入完成：新增 {added} 档，跳过 {skipped} 行",
        status_code=303,
    )
