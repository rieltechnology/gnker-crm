"""Platform export — batch-generate marketplace upload files (phase 4).

Flow: /export (pick items + target platform + category) -> prepare (fill
in missing required fields + per-platform prices) -> build (download the
file). The CRM only generates files; the user uploads them in the
platform's Seller Center.

The iron rule is enforced twice: the prepare page never offers the source
platform as a target, and build_export_file() refuses same-platform items
server-side and reports them. Every successful export writes ExportLog
rows (source -> target, SKU, time).
"""

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import ExportLog, SourcingItem, SourcingPlatformPrice
from app.models.platform_export import TARGET_PLATFORMS, allowed_targets
from app.rendering import templates
from app.routers.common import page_ctx, parse_decimal, parse_int
from app.services import platform_export as export_service
from app.services import pricing as pricing_service

router = APIRouter(tags=["export"])

# Item fields the prepare page can fill in (form name -> model attribute).
ITEM_FIELDS = [
    "description", "brand", "category", "gtin", "weight_kg", "length_cm",
    "width_cm", "height_cm", "country_of_origin", "name_ru", "highlights",
    "box_contents", "stock_qty", "tags",
]
BULLET_FIELDS = ["bullet_1", "bullet_2", "bullet_3", "bullet_4", "bullet_5"]
PRICE_FIELDS = [
    "price", "currency", "quantity", "shipping_estimate", "fulfillment_mode",
    "target_margin_pct", "fx_rate", "old_price",
]


def _parse_ids(raw) -> list:
    ids = []
    values = raw if isinstance(raw, list) else [raw]
    for value in values:
        for part in str(value).split(","):
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
    return sorted(set(ids))


def _load_items(db: Session, ids: list) -> list:
    if not ids:
        return []
    return (
        db.query(SourcingItem)
        .filter(SourcingItem.id.in_(ids))
        .order_by(SourcingItem.id.asc())
        .all()
    )


def _price_map(db: Session, item_ids: list, platform: str) -> dict:
    rows = (
        db.query(SourcingPlatformPrice)
        .filter(
            SourcingPlatformPrice.sourcing_item_id.in_(item_ids),
            SourcingPlatformPrice.platform == platform,
        )
        .all()
    )
    return {r.sourcing_item_id: r for r in rows}


def _batch_from_form(form, template: dict) -> dict:
    """Batch-level fields (one value for the whole file) from the form.

    Template-declared batch fields arrive as batch_<key> inputs from the
    prepare page; the hub page posts the same value under the plain key
    (e.g. tax_code for Walmart), which is used as a fallback.
    """
    batch = {}
    for field in template.get("batch_fields", []):
        key = field["key"]
        value = (form.get(f"batch_{key}") or "").strip()
        if not value and form.get(key) is not None:
            value = (form.get(key) or "").strip()
        batch[key] = value
    # Backward compat: templates without declared batch fields.
    if "tax_code" not in batch and form.get("tax_code") is not None:
        batch["tax_code"] = (form.get("tax_code") or "").strip()
    return batch


def _missing_and_copy_note(template: dict, item, price_row, category: str, batch: dict,
                           copy_row=None, platform: str = "") -> tuple[list, str | None]:
    """Required columns that are still empty for one item (by column
    key), plus a note about which copy-eligible columns fall back to
    the generic fields.

    Batch-level columns are excluded from `missing`: they are filled
    once at the top of the prepare page, not per item. The fallback
    note never contains "缺少必填项", so it cannot pollute `missing`.
    An approved copy fills required fields here, exactly as it does in
    the file itself.
    """
    rows, errors, warnings = export_service.build_rows(
        template, [item], {item.id: price_row}, category, batch,
        copy_rows={item.id: copy_row} if copy_row is not None else None,
        platform=platform,
    )
    batch_keys = {
        c["key"] for c in template["columns"]
        if (c.get("source") or "").startswith("batch:")
    }
    missing = []
    for err in errors + warnings:
        if "缺少必填项" in err:
            header = err.split("「", 1)[1].split("」", 1)[0]
            for col in template["columns"]:
                if col["header"] == header and col["key"] not in batch_keys:
                    missing.append(col["key"])
    fallback = next((w for w in warnings if "用了通用文案" in w), None)
    if fallback is not None:
        note = fallback.split("：", 1)[1] if "：" in fallback else fallback
        copy_note = "AI 文案：" + note
    elif copy_row is not None:
        copy_note = "AI 文案：已批准，用平台文案导出"
    else:
        copy_note = None
    return missing, copy_note


def _prepare_ctx(db: Session, items, target: str, category: str, batch: dict,
                 errors: list | None = None):
    template = export_service.load_template(target)
    batch = export_service.apply_batch_defaults(template, batch)
    price_map = _price_map(db, [i.id for i in items], target)
    blocked = export_service.check_same_platform(items, target)
    blocked_ids = {i.id for i in blocked}
    entries = []
    for item in items:
        price_row = price_map.get(item.id)
        breakdown = None
        if (
            price_row is not None
            and price_row.price is not None
            and item.cost_price is not None
        ):
            try:
                breakdown = pricing_service.calc_backward(
                    db,
                    price=float(price_row.price),
                    cost=float(item.cost_price),
                    fx_rate=float(price_row.fx_rate) if price_row.fx_rate is not None else None,
                    cost_currency=item.cost_currency or "USD",
                    target_currency=price_row.currency or "USD",
                    platform=target,
                    category=item.category or category,
                    fulfillment_mode=price_row.fulfillment_mode or "",
                    shipping=float(price_row.shipping_estimate or 0),
                )
            except Exception:
                breakdown = None
        copy_row = (
            export_service.get_copy_row(db, item.id, target)
            if item.id not in blocked_ids
            else None
        )
        missing, copy_note = (
            _missing_and_copy_note(
                template, item, price_row, category, batch,
                copy_row=copy_row, platform=target,
            )
            if item.id not in blocked_ids
            else ([], None)
        )
        entries.append(
            {
                "item": item,
                "blocked": item.id in blocked_ids,
                "price_row": price_row,
                "missing": missing,
                "copy_note": copy_note,
                "breakdown": breakdown,
            }
        )
    return {
        "entries": entries,
        "target": target,
        "template": template,
        "category": category,
        "tax_code": batch.get("tax_code", ""),
        "batch_fields": template.get("batch_fields", []),
        "batch": dict(batch),
        "template_warnings": template.get("warnings", []),
        "has_skip_columns": any(
            c.get("skip_row_if_missing") for c in template["columns"]
        ),
        "targets": TARGET_PLATFORMS,
        "errors": errors or [],
    }


# ---- Pages ----

@router.get("/export")
def export_hub(request: Request, item: int | None = None, db: Session = Depends(get_db)):
    """Pick items and a target platform. `?item=<id>` pre-checks one item."""
    items = db.query(SourcingItem).order_by(SourcingItem.id.desc()).all()
    return templates.TemplateResponse(
        request,
        "export/hub.html",
        page_ctx(
            request,
            "export",
            items=items,
            targets=TARGET_PLATFORMS,
            preselected=item,
            templates={p: export_service.load_template(p) for p in TARGET_PLATFORMS},
        ),
    )


@router.post("/export/prepare")
async def export_prepare(
    request: Request, db: Session = Depends(get_db),
):
    form = await request.form()
    ids = _parse_ids(form.getlist("item_ids"))
    target = (form.get("target") or "").strip()
    category = (form.get("category") or "").strip()
    if not ids:
        return templates.TemplateResponse(
            request,
            "export/hub.html",
            page_ctx(
                request,
                "export",
                items=db.query(SourcingItem).order_by(SourcingItem.id.desc()).all(),
                targets=TARGET_PLATFORMS,
                preselected=None,
                templates={p: export_service.load_template(p) for p in TARGET_PLATFORMS},
                error="请先勾选至少一件商品。",
            ),
            status_code=400,
        )
    if target not in TARGET_PLATFORMS:
        return templates.TemplateResponse(
            request,
            "export/hub.html",
            page_ctx(
                request,
                "export",
                items=db.query(SourcingItem).order_by(SourcingItem.id.desc()).all(),
                targets=TARGET_PLATFORMS,
                preselected=None,
                templates={p: export_service.load_template(p) for p in TARGET_PLATFORMS},
                error="请选择目标平台。",
            ),
            status_code=400,
        )
    items = _load_items(db, ids)
    batch = _batch_from_form(form, export_service.load_template(target))
    ctx = _prepare_ctx(db, items, target, category, batch)
    ctx["allowed_targets_note"] = (
        "按规则，来源平台与目标平台相同的商品不会导出（已在下表标出）。"
    )
    return templates.TemplateResponse(
        request, "export/prepare.html", page_ctx(request, "export", **ctx)
    )


@router.post("/export/build")
async def export_build(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    ids = _parse_ids(form.getlist("item_ids"))
    target = (form.get("target") or "").strip()
    category = (form.get("category") or "").strip()
    items = _load_items(db, ids)
    if not items or target not in TARGET_PLATFORMS:
        return JSONResponse({"error": "请选择商品和目标平台"}, status_code=400)
    batch = _batch_from_form(form, export_service.load_template(target))
    # Save what the user filled in on the prepare page first.
    for item in items:
        prefix = f"item-{item.id}-"
        changed = False
        for field in ITEM_FIELDS:
            if prefix + field in form:
                raw = (form.get(prefix + field) or "").strip()
                if field in ("weight_kg", "length_cm", "width_cm", "height_cm"):
                    setattr(item, field, parse_decimal(raw))
                elif field == "stock_qty":
                    setattr(item, field, parse_int(raw))
                else:
                    setattr(item, field, raw)
                changed = True
        bullets = []
        for i, key in enumerate(BULLET_FIELDS, start=1):
            raw = (form.get(f"{prefix}bullet_{i}") or "").strip()
            if raw:
                bullets.append(raw)
        if any(f"{prefix}bullet_{i}" in form for i in range(1, 6)):
            item.bullets = bullets
            changed = True
        if changed:
            db.add(item)
        # Per-platform price row.
        pprefix = f"price-{item.id}-"
        if any(k.startswith(pprefix) for k in form.keys()):
            row = export_service.get_price_row(db, item.id, target)
            if row is None:
                from app.models.platform_export import PLATFORM_CURRENCIES

                row = SourcingPlatformPrice(
                    sourcing_item_id=item.id,
                    platform=target,
                    currency=PLATFORM_CURRENCIES.get(target, "USD"),
                )
                db.add(row)
            if pprefix + "price" in form:
                row.price = parse_decimal(form.get(pprefix + "price"))
            if pprefix + "currency" in form:
                row.currency = (form.get(pprefix + "currency") or "USD").strip().upper()[:3]
            if pprefix + "quantity" in form:
                row.quantity = parse_int(form.get(pprefix + "quantity"), 1) or 1
            if pprefix + "shipping" in form:
                row.shipping_estimate = parse_decimal(form.get(pprefix + "shipping"))
            if pprefix + "fulfillment" in form:
                row.fulfillment_mode = (form.get(pprefix + "fulfillment") or "").strip()
            if pprefix + "margin" in form:
                row.target_margin_pct = parse_decimal(form.get(pprefix + "margin"))
            if pprefix + "fx" in form:
                row.fx_rate = parse_decimal(form.get(pprefix + "fx"))
            if pprefix + "old_price" in form:
                row.old_price = parse_decimal(form.get(pprefix + "old_price"))
            db.add(row)
    db.commit()
    # Re-load fresh state, then build.
    items = _load_items(db, ids)
    user = getattr(request.state, "user", None)
    filename, media_type, data, blocked, errors, warnings = export_service.build_export_file(
        db, items, target, category, batch,
        created_by_id=user.id if user is not None else None,
    )
    if errors:
        ctx = _prepare_ctx(db, items, target, category, batch, errors=errors)
        return templates.TemplateResponse(
            request, "export/prepare.html", page_ctx(request, "export", **ctx),
            status_code=400,
        )
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export/logs")
def export_logs(request: Request, db: Session = Depends(get_db)):
    logs = db.query(ExportLog).order_by(ExportLog.id.desc()).limit(200).all()
    return templates.TemplateResponse(
        request, "export/logs.html", page_ctx(request, "export", logs=logs)
    )


# ---- JSON APIs ----

@router.get("/api/export/platforms")
def api_platforms():
    return export_service.list_templates()


@router.get("/api/pricing/calc")
def api_pricing_calc(
    request: Request,
    cost: str | None = None,
    cost_currency: str = "USD",
    fx_rate: str | None = None,
    platform: str = "",
    category: str = "",
    fulfillment: str = "",
    shipping: str = "0",
    target_margin: str | None = None,
    price: str | None = None,
    db: Session = Depends(get_db),
):
    """Pricing calculator API.

    Give `price` for a backward breakdown, or `target_margin` (percent) to
    solve for a suggested price. cost is required in both cases.
    """
    cost_value = parse_decimal(cost)
    if cost_value is None:
        return JSONResponse({"error": "请填写采购成本价"}, status_code=400)
    if platform not in TARGET_PLATFORMS:
        return JSONResponse({"error": "请选择目标平台"}, status_code=400)
    fx = parse_decimal(fx_rate)
    ship = parse_decimal(shipping)
    target_currency = (request.query_params.get("target_currency") or "").strip().upper()
    if not target_currency:
        from app.models.platform_export import PLATFORM_CURRENCIES

        target_currency = PLATFORM_CURRENCIES.get(platform, "USD")
    try:
        if price:
            price_value = parse_decimal(price)
            if price_value is None:
                return JSONResponse({"error": "售价格式不对"}, status_code=400)
            result = pricing_service.calc_backward(
                db,
                price=float(price_value),
                cost=float(cost_value),
                fx_rate=float(fx) if fx is not None else None,
                cost_currency=(cost_currency or "USD").upper(),
                target_currency=target_currency,
                platform=platform,
                category=category,
                fulfillment_mode=fulfillment,
                shipping=float(ship or 0),
            )
        else:
            margin = parse_decimal(target_margin)
            if margin is None:
                return JSONResponse(
                    {"error": "请给售价，或给目标利润率来反推建议价"}, status_code=400
                )
            result = pricing_service.calc_forward(
                db,
                cost=float(cost_value),
                fx_rate=float(fx) if fx is not None else None,
                cost_currency=(cost_currency or "USD").upper(),
                target_currency=target_currency,
                platform=platform,
                category=category,
                fulfillment_mode=fulfillment,
                shipping=float(ship or 0),
                target_margin_pct=float(margin),
            )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return result
