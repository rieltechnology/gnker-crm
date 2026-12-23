"""Sourcing (仓储采集 / 采购找货源) — list, detail, create, edit (pages + JSON API).

Workflow: paste a marketplace link (Walmart, Amazon, …), optionally prefill
the title/image from the page, reverse-image-search the photo to find a
supplier on 1688 / Pinduoduo / Taobao, paste candidate links back, pick the
best one. Later, an order is fulfilled by looking the SKU up here — the SKU
quick lookup and GET /api/sourcing/by-sku/{sku} return the purchase link.

No automatic cross-marketplace image matching is claimed or attempted: the
reverse-image search happens on the search engines' own pages (links carry
the image URL), and the user pastes back what they find.
"""

from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import ExportLog, SourcingImage, SourcingItem, SupplierCandidate, User
from app.models.platform_export import (
    FULFILLMENT_MODES,
    PLATFORM_CURRENCIES,
    TARGET_PLATFORMS,
    SourcingPlatformCopy,
    SourcingPlatformPrice,
    allowed_targets,
)
from app.models.sourcing import SourcingStatus
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query, parse_decimal, parse_int
from app.services import ai_chain
from app.services import image_store
from app.services import pricing as pricing_service
from app.services import sourcing_ai
from app.services.api_tokens import verify_token
from app.services.auth import get_manager_or_admin
from app.services.security_guards import clean_http_url
from app.services.image_search import image_search_1688_url, image_search_links
from app.services.og_fetch import fetch_og
from app.services.platform_export import copy_summary, get_copy_rows_for_item, get_price_row

router = APIRouter(tags=["sourcing"])

STATUSES = list(SourcingStatus)
SOURCE_PLATFORMS = [
    "Walmart", "Amazon", "Lazada", "OZON", "Etsy", "MercadoLibre", "Coupang",
    "Fruugo", "Allegro", "eMAG", "eBay", "Shopee", "AliExpress", "其他",
]
SUPPLIER_PLATFORMS = ["1688", "拼多多", "淘宝", "其他"]

# Domain -> platform name, for the collector extension's auto-detection.
DOMAIN_PLATFORMS = {
    "walmart.com": "Walmart",
    "amazon.com": "Amazon",
    "amazon.co.uk": "Amazon",
    "amazon.de": "Amazon",
    "amazon.ca": "Amazon",
    "amazon.com.au": "Amazon",
    "amazon.co.jp": "Amazon",
    "lazada.com": "Lazada",
    "lazada.co.id": "Lazada",
    "lazada.com.my": "Lazada",
    "lazada.sg": "Lazada",
    "lazada.com.ph": "Lazada",
    "lazada.co.th": "Lazada",
    "lazada.vn": "Lazada",
    "ozon.ru": "OZON",
    "etsy.com": "Etsy",
    "mercadolibre.com.mx": "MercadoLibre",
    "mercadolibre.com.br": "MercadoLibre",
    "mercadolibre.com.ar": "MercadoLibre",
    "mercadolibre.cl": "MercadoLibre",
    "mercadolibre.com.co": "MercadoLibre",
    "mercadolibre.com.pe": "MercadoLibre",
    "mercadolibre.com.uy": "MercadoLibre",
    "coupang.com": "Coupang",
    "fruugo.com": "Fruugo",
    "fruugo.co.uk": "Fruugo",
    "fruugo.de": "Fruugo",
    "fruugo.fr": "Fruugo",
    "fruugo.es": "Fruugo",
    "fruugo.it": "Fruugo",
    "allegro.pl": "Allegro",
    "emag.ro": "eMAG",
    "emag.bg": "eMAG",
    "emag.hu": "eMAG",
    "ebay.com": "eBay",
    "ebay.co.uk": "eBay",
    "shopee.com": "Shopee",
    "shopee.sg": "Shopee",
    "shopee.com.my": "Shopee",
    "shopee.co.id": "Shopee",
    "shopee.ph": "Shopee",
    "shopee.co.th": "Shopee",
    "shopee.vn": "Shopee",
    "aliexpress.com": "AliExpress",
}


def detect_platform(url: str) -> str:
    """Guess the marketplace from a product URL's host ("" when unknown)."""
    from urllib.parse import urlparse

    try:
        host = (urlparse(url or "").hostname or "").lower()
    except ValueError:
        return ""
    for domain, platform in DOMAIN_PLATFORMS.items():
        if host == domain or host.endswith("." + domain):
            return platform
    return ""


def _serialize(item: SourcingItem) -> dict:
    return {
        "id": item.id,
        "sku": item.sku,
        "title": item.title,
        "source_platform": item.source_platform,
        "source_url": item.source_url,
        "source_price": float(item.source_price) if item.source_price is not None else None,
        "source_currency": item.source_currency,
        "image_urls": item.images,
        "supplier_platform": item.supplier_platform,
        "supplier_url": item.supplier_url,
        "supplier_price": float(item.supplier_price) if item.supplier_price is not None else None,
        "supplier_currency": item.supplier_currency,
        "cost_price": float(item.cost_price) if item.cost_price is not None else None,
        "cost_currency": item.cost_currency,
        "stock_qty": item.stock_qty,
        "tags": item.tags or "",
        "stored_images": [
            {
                "source_url": img.source_url,
                "status": img.status,
                "local_url": image_store.public_url(img.local_path)
                if img.local_path
                else None,
                "derivative_url": image_store.public_url(img.derivative_path)
                if img.derivative_path
                else None,
                "width": img.width,
                "height": img.height,
                "bytes": img.bytes,
                "error": img.error or "",
            }
            for img in sorted(item.stored_images, key=lambda i: i.position)
        ],
        "status": item.status.value,
        "notes": item.notes,
        "candidates": [
            {
                "id": c.id,
                "platform": c.platform,
                "url": c.url,
                "price": float(c.price) if c.price is not None else None,
                "currency": c.currency,
                "note": c.note,
                "is_best": c.is_best,
            }
            for c in item.candidates
        ],
        "created_at": item.created_at.isoformat() if item.created_at else None,
    }


def _clean_url_or_400(raw, field: str = "链接") -> str:
    """Only http/https URLs are stored (javascript:/data: rejected)."""
    cleaned = clean_http_url(raw)
    if cleaned is None:
        raise HTTPException(status_code=400, detail=f"{field}只允许 http/https 地址")
    return cleaned


def _clean_image_urls(images) -> list:
    """Keep only storable image URLs (http/https or our /uploads/)."""
    cleaned = []
    for raw in images or []:
        url = clean_http_url(raw, allow_local_uploads=True)
        if url:
            cleaned.append(url)
    return cleaned


def _parse_images(raw: str) -> list:
    """One image URL per line (also accepts semicolons)."""
    urls = []
    for part in (raw or "").replace(";", "\n").splitlines():
        url = part.strip()
        if url:
            urls.append(url)
    return _clean_image_urls(urls)


def _apply_filters(db: Session, q: str | None, status: str | None, platform: str | None):
    query = db.query(SourcingItem)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (SourcingItem.sku.ilike(like)) | (SourcingItem.title.ilike(like))
        )
    if status:
        try:
            query = query.filter(SourcingItem.status == SourcingStatus(status))
        except ValueError:
            pass
    if platform:
        query = query.filter(
            (SourcingItem.source_platform == platform)
            | (SourcingItem.supplier_platform == platform)
        )
    return query.order_by(SourcingItem.id.desc())


# ---- Pages ----

@router.get("/sourcing")
def list_page(request: Request):
    """Old entry -> 货源中心采集列表 tab (query preserved)."""
    qs = request.url.query
    return RedirectResponse(
        url="/sourcing-center?tab=list" + (f"&{qs}" if qs else ""),
        status_code=303)


@router.get("/sourcing-center")
def center_page(
    request: Request,
    tab: str = "list",
    q: str | None = None,
    status: str | None = None,
    platform: str | None = None,
    item: int | None = None,
    db: Session = Depends(get_db),
):
    """货源中心：采集列表 / 采集插件 / AI 文案 / 平台导出 one module."""
    from app.services import platform_export as export_service

    if tab not in ("list", "plugin", "ai", "export"):
        tab = "list"
    pagination = paginate_query(_apply_filters(db, q, status, platform), request)
    items = pagination.items
    all_items = db.query(SourcingItem).order_by(SourcingItem.id.desc()).all()
    return templates.TemplateResponse(
        request,
        "sourcing/center.html",
        page_ctx(
            request,
            "sourcing",
            tab=tab,
            export_items=all_items,
            targets=TARGET_PLATFORMS,
            preselected=item,
            templates={p: export_service.load_template(p)
                       for p in TARGET_PLATFORMS},
            items=items,
            pagination=pagination,
            statuses=STATUSES,
            source_platforms=SOURCE_PLATFORMS,
            supplier_platforms=SUPPLIER_PLATFORMS,
            platforms=sorted(set(SOURCE_PLATFORMS + SUPPLIER_PLATFORMS)),
            q=q or "",
            status=status or "",
            platform=platform or "",
            storage_usage=image_store.storage_usage(db),
            copy_summaries=copy_summary(db, [i.id for i in items]),
        ),
    )


@router.get("/sourcing/quick")
def quick_lookup(request: Request, sku: str = "", db: Session = Depends(get_db)):
    """SKU quick lookup: jump straight to the item, or to the list filtered
    by that SKU when it does not exist yet."""
    sku = (sku or "").strip()
    if sku:
        item = db.query(SourcingItem).filter(SourcingItem.sku == sku).first()
        if item is not None:
            return RedirectResponse(url=f"/sourcing/{item.id}", status_code=303)
    return RedirectResponse(url=f"/sourcing?q={sku}", status_code=303)


@router.get("/sourcing/new")
def new_page(request: Request):
    return templates.TemplateResponse(
        request,
        "sourcing/form.html",
        page_ctx(
            request,
            "sourcing",
            item=None,
            statuses=STATUSES,
            source_platforms=SOURCE_PLATFORMS,
            supplier_platforms=SUPPLIER_PLATFORMS,
            error="",
        ),
    )


@router.post("/sourcing/new")
def create_page(
    request: Request,
    sku: str = Form(...),
    title: str = Form(""),
    source_platform: str = Form(""),
    source_url: str = Form(""),
    source_price: str = Form(""),
    source_currency: str = Form("USD"),
    image_urls: str = Form(""),
    supplier_platform: str = Form(""),
    supplier_url: str = Form(""),
    supplier_price: str = Form(""),
    supplier_currency: str = Form("USD"),
    cost_price: str = Form(""),
    cost_currency: str = Form("USD"),
    status: str = Form(SourcingStatus.PENDING.value),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    sku = sku.strip()
    if db.query(SourcingItem).filter(SourcingItem.sku == sku).first():
        return templates.TemplateResponse(
            request,
            "sourcing/form.html",
            page_ctx(
                request,
                "sourcing",
                item=None,
                statuses=STATUSES,
                source_platforms=SOURCE_PLATFORMS,
                supplier_platforms=SUPPLIER_PLATFORMS,
                error=f"SKU {sku} 已存在",
            ),
            status_code=400,
        )
    try:
        status_value = SourcingStatus(status)
    except ValueError:
        status_value = SourcingStatus.PENDING
    item = SourcingItem(
        sku=sku,
        title=title.strip(),
        source_platform=source_platform.strip(),
        source_url=_clean_url_or_400(source_url, "来源链接"),
        source_price=parse_decimal(source_price),
        source_currency=(source_currency or "USD").strip().upper()[:3],
        supplier_platform=supplier_platform.strip(),
        supplier_url=_clean_url_or_400(supplier_url, "货源链接"),
        supplier_price=parse_decimal(supplier_price),
        supplier_currency=(supplier_currency or "USD").strip().upper()[:3],
        cost_price=parse_decimal(cost_price),
        cost_currency=(cost_currency or "USD").strip().upper()[:3],
        status=status_value,
        notes=notes.strip(),
    )
    item.images = _parse_images(image_urls)
    db.add(item)
    db.commit()
    image_store.enqueue_images(db, item)
    return RedirectResponse(url=f"/sourcing/{item.id}", status_code=303)


@router.get("/sourcing/{item_id}")
def detail_page(request: Request, item_id: int, ok: str = "", error: str = "",
                db: Session = Depends(get_db)):
    item = db.get(SourcingItem, item_id)
    if item is None:
        return RedirectResponse(url="/sourcing", status_code=303)
    return templates.TemplateResponse(
        request,
        "sourcing/detail.html",
        page_ctx(
            request,
            "sourcing",
            item=item,
            ok=ok,
            error=error,
            search_links=image_search_links(
                item.images[0] if item.images else "", item.title
            ),
            search_1688_url=image_search_1688_url(item.title),
            supplier_platforms=SUPPLIER_PLATFORMS,
            export_targets=allowed_targets(item.source_platform),
            stored_images=sorted(item.stored_images, key=lambda i: i.position),
            has_exports=bool(
                db.query(ExportLog)
                .filter(ExportLog.sourcing_item_id == item.id)
                .first()
            ),
            copy_rows=get_copy_rows_for_item(db, item.id),
            ai_targets=allowed_targets(item.source_platform),
            ai_title_limits=sourcing_ai.PLATFORM_TITLE_LIMITS,
            ai_copy_attrs=sourcing_ai.PLATFORM_ATTRIBUTES,
        ),
    )


@router.get("/sourcing/{item_id}/edit")
def edit_page(request: Request, item_id: int, db: Session = Depends(get_db)):
    """Rich edit page (phase 4): product data + per-platform price table."""
    item = db.get(SourcingItem, item_id)
    if item is None:
        return RedirectResponse(url="/sourcing", status_code=303)
    price_rows = {
        p: get_price_row(db, item.id, p) for p in TARGET_PLATFORMS
    }
    breakdowns = {}
    for platform, row in price_rows.items():
        if (
            row is not None
            and row.price is not None
            and item.cost_price is not None
        ):
            try:
                breakdowns[platform] = pricing_service.calc_backward(
                    db,
                    price=float(row.price),
                    cost=float(item.cost_price),
                    fx_rate=float(row.fx_rate) if row.fx_rate is not None else None,
                    cost_currency=item.cost_currency or "USD",
                    target_currency=row.currency or "USD",
                    platform=platform,
                    category=item.category or "",
                    fulfillment_mode=row.fulfillment_mode or "",
                    shipping=float(row.shipping_estimate or 0),
                )
            except Exception:
                breakdowns[platform] = None
    return templates.TemplateResponse(
        request,
        "sourcing/edit.html",
        page_ctx(
            request,
            "sourcing",
            item=item,
            statuses=STATUSES,
            source_platforms=SOURCE_PLATFORMS,
            supplier_platforms=SUPPLIER_PLATFORMS,
            platforms=TARGET_PLATFORMS,
            platform_currencies=PLATFORM_CURRENCIES,
            fulfillment_modes=FULFILLMENT_MODES,
            price_rows=price_rows,
            breakdowns=breakdowns,
            copy_rows=get_copy_rows_for_item(db, item.id),
            ai_targets=allowed_targets(item.source_platform),
            ai_title_limits=sourcing_ai.PLATFORM_TITLE_LIMITS,
            ai_copy_attrs=sourcing_ai.PLATFORM_ATTRIBUTES,
            error="",
        ),
    )


@router.post("/sourcing/{item_id}/edit")
async def update_page(
    item_id: int, request: Request, db: Session = Depends(get_db)
):
    """Save the rich edit page: product data + per-platform price rows."""
    item = db.get(SourcingItem, item_id)
    if item is None:
        return RedirectResponse(url="/sourcing", status_code=303)
    form = await request.form()
    item.sku = (form.get("sku") or item.sku).strip()
    item.title = (form.get("title") or "").strip()
    item.source_platform = (form.get("source_platform") or "").strip()
    item.source_url = _clean_url_or_400(form.get("source_url"), "来源链接")
    item.source_price = parse_decimal(form.get("source_price"))
    item.source_currency = (form.get("source_currency") or "USD").strip().upper()[:3]
    item.images = _parse_images(form.get("image_urls") or "")
    item.supplier_platform = (form.get("supplier_platform") or "").strip()
    item.supplier_url = _clean_url_or_400(form.get("supplier_url"), "货源链接")
    item.supplier_price = parse_decimal(form.get("supplier_price"))
    item.supplier_currency = (form.get("supplier_currency") or "USD").strip().upper()[:3]
    item.cost_price = parse_decimal(form.get("cost_price"))
    item.cost_currency = (form.get("cost_currency") or "USD").strip().upper()[:3]
    item.description = (form.get("description") or "").strip()
    item.brand = (form.get("brand") or "").strip()
    item.category = (form.get("category") or "").strip()
    item.gtin = (form.get("gtin") or "").strip()
    item.weight_kg = parse_decimal(form.get("weight_kg"))
    item.length_cm = parse_decimal(form.get("length_cm"))
    item.width_cm = parse_decimal(form.get("width_cm"))
    item.height_cm = parse_decimal(form.get("height_cm"))
    item.country_of_origin = (form.get("country_of_origin") or "").strip()
    item.name_ru = (form.get("name_ru") or "").strip()
    item.highlights = (form.get("highlights") or "").strip()
    item.box_contents = (form.get("box_contents") or "").strip()
    item.stock_qty = parse_int(form.get("stock_qty"))
    item.tags = (form.get("tags") or "").strip()
    bullets = []
    for i in range(1, 6):
        raw = (form.get(f"bullet_{i}") or "").strip()
        if raw:
            bullets.append(raw)
    item.bullets = bullets
    try:
        item.status = SourcingStatus(form.get("status") or item.status.value)
    except ValueError:
        pass
    item.notes = (form.get("notes") or "").strip()
    # Per-platform price rows (one per target platform).
    for platform in TARGET_PLATFORMS:
        key = platform.lower()
        prefix = f"price_{key}_"
        if not any(k.startswith(prefix) for k in form.keys()):
            continue
        row = get_price_row(db, item.id, platform)
        if row is None:
            row = SourcingPlatformPrice(
                sourcing_item_id=item.id,
                platform=platform,
                currency=PLATFORM_CURRENCIES.get(platform, "USD"),
            )
            db.add(row)
        row.price = parse_decimal(form.get(prefix + "price"))
        if form.get(prefix + "currency"):
            row.currency = form.get(prefix + "currency").strip().upper()[:3]
        row.quantity = parse_int(form.get(prefix + "quantity"), 1) or 1
        row.shipping_estimate = parse_decimal(form.get(prefix + "shipping"))
        row.fulfillment_mode = (form.get(prefix + "fulfillment") or "").strip()
        row.target_margin_pct = parse_decimal(form.get(prefix + "margin"))
        row.fx_rate = parse_decimal(form.get(prefix + "fx"))
        row.old_price = parse_decimal(form.get(prefix + "old_price"))
        db.add(row)
    db.commit()
    image_store.enqueue_images(db, item)
    return RedirectResponse(url=f"/sourcing/{item.id}", status_code=303)


@router.post("/sourcing/{item_id}/ai-copy/generate")
async def generate_ai_copy_page(
    item_id: int, request: Request, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    """Generate AI listing-copy drafts for the selected target platforms.

    Generation only ever writes drafts: nothing is auto-approved, and a
    re-generation beside an approved copy lands in the draft fields.
    """
    item = db.get(SourcingItem, item_id)
    if item is None:
        return RedirectResponse(url="/sourcing", status_code=303)
    if not ai_chain.is_configured():
        return RedirectResponse(
            url=f"/sourcing/{item_id}?error="
            + quote("AI 未配置：请先在「设置 → 搜索密钥」里填入一个 AI 的 Key（如 Gemini）。"),
            status_code=303,
        )
    form = await request.form()
    platforms = [p for p in form.getlist("platforms") if p in TARGET_PLATFORMS]
    if not platforms:
        return RedirectResponse(
            url=f"/sourcing/{item_id}?error=" + quote("请至少选择一个目标平台。"),
            status_code=303,
        )
    rows, errors = sourcing_ai.generate_copies(db, item, platforms)
    parts = []
    if rows:
        parts.append(
            f"已生成 {len(rows)} 个平台文案草稿：{'、'.join(r.platform for r in rows)}"
        )
    if errors:
        parts.append(
            "失败：" + "；".join(f"{p}（{m}）" for p, m in errors.items())
        )
    msg = "；".join(parts) or "未生成任何文案。"
    key = "ok" if rows else "error"
    return RedirectResponse(
        url=f"/sourcing/{item_id}?{key}=" + quote(msg), status_code=303
    )


def _copy_row_or_redirect(db, item_id, platform):
    """The copy row for (item, platform), or (None, redirect response)."""
    row = (
        db.query(SourcingPlatformCopy)
        .filter(
            SourcingPlatformCopy.sourcing_item_id == item_id,
            SourcingPlatformCopy.platform == platform,
        )
        .first()
    )
    if row is None:
        return None, RedirectResponse(
            url=f"/sourcing/{item_id}?error=" + quote(f"{platform} 还没有文案草稿。"),
            status_code=303,
        )
    return row, None


@router.post("/sourcing/{item_id}/ai-copy/{platform}/approve")
def approve_ai_copy_page(
    item_id: int, platform: str, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    item = db.get(SourcingItem, item_id)
    if item is None:
        return RedirectResponse(url="/sourcing", status_code=303)
    row, redirect = _copy_row_or_redirect(db, item_id, platform)
    if redirect is not None:
        return redirect
    sourcing_ai.approve_copy(db, row)
    return RedirectResponse(
        url=f"/sourcing/{item_id}?ok=" + quote(f"{platform} 文案已批准，导出时会使用它。"),
        status_code=303,
    )


@router.post("/sourcing/{item_id}/ai-copy/{platform}/discard-draft")
def discard_ai_copy_page(item_id: int, platform: str, db: Session = Depends(get_db)):
    item = db.get(SourcingItem, item_id)
    if item is None:
        return RedirectResponse(url="/sourcing", status_code=303)
    row, redirect = _copy_row_or_redirect(db, item_id, platform)
    if redirect is not None:
        return redirect
    if not row.has_pending_draft:
        return RedirectResponse(
            url=f"/sourcing/{item_id}?error=" + quote(f"{platform} 没有待确认的新草稿。"),
            status_code=303,
        )
    sourcing_ai.discard_draft(db, row)
    return RedirectResponse(
        url=f"/sourcing/{item_id}?ok=" + quote(f"{platform} 新草稿已丢弃，原批准文案未变。"),
        status_code=303,
    )


@router.post("/sourcing/{item_id}/ai-copy/{platform}/save")
async def save_ai_copy_page(item_id: int, platform: str, request: Request,
                            db: Session = Depends(get_db)):
    """Save the human's edits to a draft.

    A draft-status row is edited in place; an approved row's edits
    become a pending draft beside it (the approved copy is never
    edited in place).
    """
    item = db.get(SourcingItem, item_id)
    if item is None:
        return RedirectResponse(url="/sourcing", status_code=303)
    row, redirect = _copy_row_or_redirect(db, item_id, platform)
    if redirect is not None:
        return redirect
    form = await request.form()
    bullets = [(form.get(f"bullet_{i}") or "") for i in range(1, 6)]
    attributes = {
        key: form.get(f"attr_{key}") or ""
        for key in sourcing_ai.PLATFORM_ATTRIBUTES.get(platform, [])
    }
    was_draft = row.status == "draft"
    sourcing_ai.save_draft_edits(
        db,
        row,
        title=form.get("title") or "",
        description=form.get("description") or "",
        bullets=bullets,
        attributes=attributes,
    )
    msg = (
        "已保存草稿修改。"
        if was_draft
        else "已保存为新草稿（待确认），原批准文案未改。"
    )
    return RedirectResponse(
        url=f"/sourcing/{item_id}?ok=" + quote(msg), status_code=303
    )


@router.post("/sourcing/{item_id}/delete")
def delete_page(
    item_id: int, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    item = db.get(SourcingItem, item_id)
    if item is not None:
        # Rehosted images: delete the files first — the DB rows cascade
        # with the item, but the files on disk need explicit removal.
        # Per-item rows go with the item. Supplier candidates already
        # cascade via the SourcingItem.candidates relationship; price rows
        # and AI copy rows have no cascade, so delete them first. Export
        # logs are an audit trail: keep the row (with its SKU) and only
        # drop the link to the deleted item, otherwise the plain delete
        # below hits the FK and the request 500s.
        image_store.delete_item_files(db, item)
        db.query(SourcingPlatformPrice).filter(
            SourcingPlatformPrice.sourcing_item_id == item.id
        ).delete(synchronize_session=False)
        db.query(SourcingPlatformCopy).filter(
            SourcingPlatformCopy.sourcing_item_id == item.id
        ).delete(synchronize_session=False)
        db.query(ExportLog).filter(
            ExportLog.sourcing_item_id == item.id
        ).update({"sourcing_item_id": None}, synchronize_session=False)
        db.delete(item)
        db.commit()
    return RedirectResponse(url="/sourcing", status_code=303)


@router.post("/sourcing/{item_id}/candidates")
def add_candidate_page(
    item_id: int,
    platform: str = Form(...),
    url: str = Form(...),
    price: str = Form(""),
    currency: str = Form("USD"),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    item = db.get(SourcingItem, item_id)
    if item is None:
        return RedirectResponse(url="/sourcing", status_code=303)
    candidate = SupplierCandidate(
        sourcing_item_id=item_id,
        platform=platform.strip(),
        url=_clean_url_or_400(url, "候选货源链接"),
        price=parse_decimal(price),
        currency=(currency or "USD").strip().upper()[:3],
        note=note.strip(),
    )
    db.add(candidate)
    db.commit()
    return RedirectResponse(url=f"/sourcing/{item_id}", status_code=303)


@router.post("/sourcing/{item_id}/candidates/{candidate_id}/best")
def set_best_page(item_id: int, candidate_id: int, db: Session = Depends(get_db)):
    item = db.get(SourcingItem, item_id)
    candidate = db.get(SupplierCandidate, candidate_id)
    if item is None or candidate is None or candidate.sourcing_item_id != item_id:
        return RedirectResponse(url="/sourcing", status_code=303)
    _set_best(db, item, candidate)
    db.commit()
    return RedirectResponse(url=f"/sourcing/{item_id}", status_code=303)


@router.post("/sourcing/{item_id}/candidates/{candidate_id}/delete")
def delete_candidate_page(
    item_id: int, candidate_id: int, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    candidate = db.get(SupplierCandidate, candidate_id)
    if candidate is not None and candidate.sourcing_item_id == item_id:
        db.delete(candidate)
        db.commit()
    return RedirectResponse(url=f"/sourcing/{item_id}", status_code=303)


def _set_best(db: Session, item: SourcingItem, candidate: SupplierCandidate) -> None:
    """Mark one candidate best and copy it into the item's supplier fields."""
    for other in item.candidates:
        other.is_best = False
    candidate.is_best = True
    item.supplier_platform = candidate.platform
    # Legacy rows could hold a non-http URL; never copy it across.
    item.supplier_url = clean_http_url(candidate.url) or ""
    item.supplier_price = candidate.price
    item.supplier_currency = candidate.currency
    if item.status == SourcingStatus.PENDING:
        item.status = SourcingStatus.FOUND


# ---- JSON API ----

@router.get("/api/sourcing/by-sku/{sku}")
def api_by_sku(sku: str, db: Session = Depends(get_db)):
    """Look a product up by SKU and get its purchase link back."""
    item = db.query(SourcingItem).filter(SourcingItem.sku == sku).first()
    if item is None:
        return JSONResponse({"error": "not found", "sku": sku}, status_code=404)
    return {
        "sku": item.sku,
        "title": item.title,
        "status": item.status.value,
        "purchase_url": item.supplier_url,
        "purchase_platform": item.supplier_platform,
        "purchase_price": float(item.supplier_price) if item.supplier_price is not None else None,
        "purchase_currency": item.supplier_currency,
        "cost_price": float(item.cost_price) if item.cost_price is not None else None,
        "cost_currency": item.cost_currency,
        "source_url": item.source_url,
        "source_platform": item.source_platform,
    }


@router.get("/api/sourcing/fetch-og")
def api_fetch_og(url: str):
    """Best-effort prefill: fetch a product page's title and main image.

    Returns {"title", "image", "description"}; empty strings when the page
    could not be read (blocked, JS-rendered, timeout). Never errors out.
    """
    data = fetch_og(url)
    return {
        "title": data.get("title", ""),
        "image": data.get("image", ""),
        "description": data.get("description", ""),
    }


@router.get("/api/sourcing")
def api_list(
    q: str | None = None,
    status: str | None = None,
    platform: str | None = None,
    db: Session = Depends(get_db),
):
    return [_serialize(i) for i in _apply_filters(db, q, status, platform).all()]


@router.get("/api/sourcing/{item_id}")
def api_get(item_id: int, db: Session = Depends(get_db)):
    item = db.get(SourcingItem, item_id)
    if item is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return _serialize(item)


@router.post("/api/sourcing", status_code=201)
def api_create(payload: dict, db: Session = Depends(get_db)):
    sku = (payload.get("sku") or "").strip()
    if not sku:
        return JSONResponse({"error": "sku is required"}, status_code=400)
    if db.query(SourcingItem).filter(SourcingItem.sku == sku).first():
        return JSONResponse({"error": "sku already exists"}, status_code=400)
    status_value = SourcingStatus.PENDING
    if payload.get("status"):
        try:
            status_value = SourcingStatus(payload["status"])
        except ValueError:
            pass
    item = SourcingItem(
        sku=sku,
        title=(payload.get("title") or "").strip(),
        source_platform=(payload.get("source_platform") or "").strip(),
        source_url=_clean_url_or_400(payload.get("source_url"), "来源链接"),
        source_price=parse_decimal(payload.get("source_price")),
        source_currency=(payload.get("source_currency") or "USD").strip().upper()[:3],
        supplier_platform=(payload.get("supplier_platform") or "").strip(),
        supplier_url=_clean_url_or_400(payload.get("supplier_url"), "货源链接"),
        supplier_price=parse_decimal(payload.get("supplier_price")),
        supplier_currency=(payload.get("supplier_currency") or "USD").strip().upper()[:3],
        cost_price=parse_decimal(payload.get("cost_price")),
        cost_currency=(payload.get("cost_currency") or "USD").strip().upper()[:3],
        status=status_value,
        notes=(payload.get("notes") or "").strip(),
    )
    images = payload.get("image_urls") or []
    if isinstance(images, str):
        images = _parse_images(images)
    item.images = _clean_image_urls(images)
    item.stock_qty = parse_int(payload.get("stock_qty"))
    item.tags = (payload.get("tags") or "").strip()
    db.add(item)
    db.commit()
    db.refresh(item)
    image_store.enqueue_images(db, item)
    return _serialize(item)


@router.put("/api/sourcing/{item_id}")
def api_update(item_id: int, payload: dict, db: Session = Depends(get_db)):
    item = db.get(SourcingItem, item_id)
    if item is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    if "sku" in payload:
        item.sku = (payload["sku"] or "").strip()
    if "title" in payload:
        item.title = (payload["title"] or "").strip()
    if "source_platform" in payload:
        item.source_platform = (payload["source_platform"] or "").strip()
    if "source_url" in payload:
        item.source_url = _clean_url_or_400(payload["source_url"], "来源链接")
    if "source_price" in payload:
        item.source_price = parse_decimal(payload.get("source_price"))
    if "source_currency" in payload:
        item.source_currency = (payload["source_currency"] or "USD").strip().upper()[:3]
    if "image_urls" in payload:
        images = payload.get("image_urls") or []
        if isinstance(images, str):
            images = _parse_images(images)
        item.images = _clean_image_urls(images)
    if "supplier_platform" in payload:
        item.supplier_platform = (payload["supplier_platform"] or "").strip()
    if "supplier_url" in payload:
        item.supplier_url = _clean_url_or_400(payload["supplier_url"], "货源链接")
    if "supplier_price" in payload:
        item.supplier_price = parse_decimal(payload.get("supplier_price"))
    if "supplier_currency" in payload:
        item.supplier_currency = (payload["supplier_currency"] or "USD").strip().upper()[:3]
    if "cost_price" in payload:
        item.cost_price = parse_decimal(payload.get("cost_price"))
    if "cost_currency" in payload:
        item.cost_currency = (payload["cost_currency"] or "USD").strip().upper()[:3]
    if "stock_qty" in payload:
        item.stock_qty = parse_int(payload.get("stock_qty"))
    if "tags" in payload:
        item.tags = (payload.get("tags") or "").strip()
    if "status" in payload:
        try:
            item.status = SourcingStatus(payload["status"])
        except ValueError:
            pass
    if "notes" in payload:
        item.notes = (payload["notes"] or "").strip()
    db.commit()
    image_store.enqueue_images(db, item)
    return _serialize(item)


@router.delete("/api/sourcing/{item_id}")
def api_delete(
    item_id: int, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    item = db.get(SourcingItem, item_id)
    if item is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    # Same cleanup as delete_page: rehosted files first, then price rows
    # and AI copy rows, and keep export logs as an audit trail with the
    # link nulled.
    image_store.delete_item_files(db, item)
    db.query(SourcingPlatformPrice).filter(
        SourcingPlatformPrice.sourcing_item_id == item.id
    ).delete(synchronize_session=False)
    db.query(SourcingPlatformCopy).filter(
        SourcingPlatformCopy.sourcing_item_id == item.id
    ).delete(synchronize_session=False)
    db.query(ExportLog).filter(
        ExportLog.sourcing_item_id == item.id
    ).update({"sourcing_item_id": None}, synchronize_session=False)
    db.delete(item)
    db.commit()
    return {"deleted": item_id}


@router.post("/api/sourcing/{item_id}/candidates", status_code=201)
def api_add_candidate(item_id: int, payload: dict, db: Session = Depends(get_db)):
    item = db.get(SourcingItem, item_id)
    if item is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not (payload.get("url") or "").strip():
        return JSONResponse({"error": "url is required"}, status_code=400)
    candidate = SupplierCandidate(
        sourcing_item_id=item_id,
        platform=(payload.get("platform") or "").strip(),
        url=_clean_url_or_400(payload["url"], "候选货源链接"),
        price=parse_decimal(payload.get("price")),
        currency=(payload.get("currency") or "USD").strip().upper()[:3],
        note=(payload.get("note") or "").strip(),
    )
    db.add(candidate)
    db.commit()
    db.refresh(candidate)
    return {
        "id": candidate.id,
        "platform": candidate.platform,
        "url": candidate.url,
        "price": float(candidate.price) if candidate.price is not None else None,
        "currency": candidate.currency,
        "note": candidate.note,
        "is_best": candidate.is_best,
    }


@router.post("/api/sourcing/{item_id}/candidates/{candidate_id}/best")
def api_set_best(item_id: int, candidate_id: int, db: Session = Depends(get_db)):
    item = db.get(SourcingItem, item_id)
    candidate = db.get(SupplierCandidate, candidate_id)
    if item is None or candidate is None or candidate.sourcing_item_id != item_id:
        return JSONResponse({"error": "not found"}, status_code=404)
    _set_best(db, item, candidate)
    db.commit()
    return _serialize(item)


# ---- Collector extension API (token auth, no session cookie) ----
# These two routes are public in main.py's AuthMiddleware on purpose: the
# browser extension cannot hold a login cookie, so it authenticates with
# an API token (Settings -> API 令牌） instead. Every other route still
# requires a login.

def _require_token(request: Request, db: Session):
    """Verify the X-Api-Token header. Returns (token, error_response)."""
    token = verify_token(db, request.headers.get("X-Api-Token"))
    if token is None:
        return None, JSONResponse(
            {"error": "invalid or missing API token"}, status_code=401
        )
    return token, None


@router.get("/api/collect/ping")
def api_collect_ping(request: Request, db: Session = Depends(get_db)):
    """Token check for the extension's test-connection button."""
    token, error = _require_token(request, db)
    if error is not None:
        return error
    return {"ok": True, "user": token.user.email if token.user else ""}


@router.post("/api/sourcing/collect", status_code=201)
async def api_collect(request: Request, db: Session = Depends(get_db)):
    """Create a sourcing item from the collector extension.

    Body: {title, price, currency, image_urls[], url, platform?, sku?}.
    The platform is auto-detected from the URL when not given. Collecting
    the same product URL twice returns the existing item instead of a
    duplicate (200, "existing": true).
    """
    token, error = _require_token(request, db)
    if error is not None:
        return error
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    url = (payload.get("url") or "").strip()
    if not url:
        return JSONResponse({"error": "url is required"}, status_code=400)
    if clean_http_url(url, allow_empty=False) is None:
        return JSONResponse(
            {"error": "url must be an http/https address"}, status_code=400
        )
    existing = (
        db.query(SourcingItem).filter(SourcingItem.source_url == url).first()
    )
    if existing is not None:
        # The item already exists: 200 (not the route's default 201,
        # which means "created") with the existing record.
        return JSONResponse(
            content={**_serialize(existing), "existing": True},
            status_code=200,
        )
    import secrets as _secrets

    platform = (payload.get("platform") or "").strip() or detect_platform(url)
    sku = (payload.get("sku") or "").strip()
    if not sku:
        suffix = _secrets.token_hex(3).upper()
        code = (platform or "SRC")[:3].upper()
        sku = f"SRC-{code}-{suffix}"
        while db.query(SourcingItem).filter(SourcingItem.sku == sku).first():
            sku = f"SRC-{code}-{_secrets.token_hex(3).upper()}"
    elif db.query(SourcingItem).filter(SourcingItem.sku == sku).first():
        return JSONResponse({"error": "sku already exists"}, status_code=400)
    images = payload.get("image_urls") or []
    if isinstance(images, str):
        images = _parse_images(images)
    item = SourcingItem(
        sku=sku,
        title=(payload.get("title") or "").strip(),
        source_platform=platform,
        source_url=url,
        source_price=parse_decimal(payload.get("price")),
        source_currency=(payload.get("currency") or "USD").strip().upper()[:3],
        status=SourcingStatus.PENDING,
        notes="由采集插件创建。",
    )
    item.images = _clean_image_urls([str(u) for u in images if u])[:10]
    db.add(item)
    db.commit()
    db.refresh(item)
    image_store.enqueue_images(db, item)
    return {**_serialize(item), "existing": False}
