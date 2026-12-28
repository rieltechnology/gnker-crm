"""产品资料与认证库 — product master data, specs and attachments.

List page: every catalogue product with completeness indicators
(datasheet present, tracked certificates present/current/expired,
specs filled, website binding). Detail page: binding + structured
spec edit form, current attachments, upload form and version history.

Downloads are authenticated (AuthMiddleware) and served by asset id;
stored paths are never exposed as public /uploads links.
"""

from datetime import date

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Product
from app.models.product import SPEC_FIELDS
from app.models.product_asset import (
    CERT_TYPE_LABELS,
    TRACKED_CERT_TYPES,
    ProductAsset,
)
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query, parse_date, parse_int
from app.services import product_assets as asset_service
from app.services import wp_sync
from app.services.auth import get_admin_user, get_current_user, get_manager_or_admin

router = APIRouter(tags=["product-assets"])


def _detail_ctx(request, db, product, error="", saved=False, sync_result=""):
    assets = asset_service.assets_for_product(db, product.id)
    sync_pagination = paginate_query(
        wp_sync.logs_query(db, product.id), request, page_param="log_page")
    return page_ctx(
        request,
        "product_assets",
        product=product,
        spec_fields=SPEC_FIELDS,
        assets=assets,
        current_assets=[a for a in assets if a.is_current],
        history_assets=[a for a in assets if not a.is_current],
        completeness=asset_service.completeness_for(product, assets),
        tracked_certs=TRACKED_CERT_TYPES,
        cert_labels=CERT_TYPE_LABELS,
        today=date.today(),
        error=error,
        saved=saved,
        sync_result=sync_result,
        wp_configured=wp_sync.get_config(db).configured,
        sync_logs=sync_pagination.items,
        sync_pagination=sync_pagination,
    )


@router.get("/product-assets")
def list_page(
    request: Request,
    q: str = "",
    category: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    query = db.query(Product)
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(
            (Product.name.ilike(like)) | (Product.sku.ilike(like))
        )
    if category:
        query = query.filter(Product.category == category)
    query = query.order_by(Product.category.asc(), Product.name.asc())
    pagination = paginate_query(query, request)
    products = pagination.items
    categories = sorted(
        {p.category for p in db.query(Product).all() if p.category}
    )
    return templates.TemplateResponse(
        request,
        "product_assets/list.html",
        page_ctx(
            request,
            "product_assets",
            products=products,
            pagination=pagination,
            completeness=asset_service.completeness_map(db, products),
            tracked_certs=TRACKED_CERT_TYPES,
            cert_labels=CERT_TYPE_LABELS,
            categories=categories,
            q=q,
            category=category,
            today=date.today(),
        ),
    )


@router.get("/product-assets/{product_id}")
def detail_page(
    request: Request,
    product_id: int,
    saved: str = "",
    sync: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="not found")
    return templates.TemplateResponse(
        request,
        "product_assets/detail.html",
        _detail_ctx(
            request, db, product, saved=(saved == "1"), sync_result=sync
        ),
    )


@router.post("/product-assets/{product_id}/specs")
async def update_specs(
    request: Request,
    product_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_manager_or_admin),
):
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="not found")
    form = await request.form()

    wp_page_id_raw = str(form.get("wp_page_id") or "").strip()
    wp_page_id = parse_int(wp_page_id_raw)
    if wp_page_id_raw and (wp_page_id is None or wp_page_id <= 0):
        return templates.TemplateResponse(
            request,
            "product_assets/detail.html",
            _detail_ctx(request, db, product, error="官网页面 ID 必须是正整数"),
            status_code=400,
        )
    moq_raw = str(form.get("moq") or "").strip()
    moq = parse_int(moq_raw)
    if moq_raw and (moq is None or moq < 0):
        return templates.TemplateResponse(
            request,
            "product_assets/detail.html",
            _detail_ctx(request, db, product, error="MOQ 必须是非负整数"),
            status_code=400,
        )

    product.wp_page_id = wp_page_id
    # Accept a pasted path/URL and keep only the slug segment.
    slug = str(form.get("wp_slug") or "").strip().strip("/")
    if "/" in slug:
        slug = slug.rsplit("/", 1)[-1]
    product.wp_slug = slug[:255]
    for attr, _label, kind in SPEC_FIELDS:
        if attr == "moq":
            product.moq = moq
        else:
            value = str(form.get(attr) or "").strip()
            if kind != "textarea":
                length = getattr(Product.__table__.c[attr].type, "length", None)
                value = value[: length or 255]
            setattr(product, attr, value)
    db.commit()
    return RedirectResponse(
        url=f"/product-assets/{product.id}?saved=1", status_code=303
    )


@router.post("/product-assets/{product_id}/assets")
async def upload_asset(
    request: Request,
    product_id: int,
    file: UploadFile = File(...),
    asset_type: str = Form("datasheet"),
    cert_type: str = Form(""),
    title: str = Form(""),
    version: str = Form(""),
    issued_date: str = Form(""),
    expiry_date: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_manager_or_admin),
):
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="not found")
    issued = parse_date(issued_date)
    expiry = parse_date(expiry_date)
    if (issued_date.strip() and issued is None) or (
        expiry_date.strip() and expiry is None
    ):
        return templates.TemplateResponse(
            request,
            "product_assets/detail.html",
            _detail_ctx(request, db, product, error="日期格式不对"),
            status_code=400,
        )
    data = await file.read()
    _asset, error = asset_service.store_asset(
        db,
        product,
        data,
        file.filename or "file",
        asset_type,
        cert_type=cert_type,
        title=title,
        version=version,
        issued_date=issued,
        expiry_date=expiry,
        notes=notes,
        uploaded_by=user.id,
    )
    if error is not None:
        return templates.TemplateResponse(
            request,
            "product_assets/detail.html",
            _detail_ctx(request, db, product, error=error),
            status_code=400,
        )
    return RedirectResponse(
        url=f"/product-assets/{product.id}?saved=1", status_code=303
    )


@router.get("/product-assets/assets/{asset_id}/download")
def download_asset(
    asset_id: int,
    confirm_expired: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    asset = db.get(ProductAsset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="not found")
    # Expired certificates: manager/admin may download directly;
    # everyone else must explicitly confirm (confirm_expired=1,
    # set by the detail page after a confirm dialog).
    if (getattr(asset.asset_type, "value", asset.asset_type) == "certificate"
            and asset.expiry_status() == "expired"
            and not user.is_manager_or_admin
            and confirm_expired not in ("1", "true", "yes")):
        raise HTTPException(
            status_code=409,
            detail="该证书已过期，确认仍要下载请加 confirm_expired=1")
    try:
        path = asset_service.asset_path(asset)
    except ValueError:
        raise HTTPException(status_code=404, detail="not found")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="file missing")
    return FileResponse(
        path,
        media_type=asset.mime or "application/octet-stream",
        filename=asset.original_filename,
        content_disposition_type="attachment",
    )


# ---- WordPress sync (Phase 2, admin only) ----

@router.get("/product-assets/{product_id}/wp-preview")
def wp_preview_page(
    request: Request,
    product_id: int,
    db: Session = Depends(get_db),
    _admin=Depends(get_admin_user),
):
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="not found")
    preview, error = None, ""
    try:
        preview = wp_sync.build_preview(db, product)
    except wp_sync.WpSyncError as exc:
        error = str(exc)
    return templates.TemplateResponse(
        request,
        "product_assets/wp_preview.html",
        page_ctx(
            request, "product_assets",
            product=product, preview=preview, error=error,
        ),
    )


@router.post("/product-assets/{product_id}/wp-publish")
def wp_publish(
    product_id: int,
    db: Session = Depends(get_db),
    admin=Depends(get_admin_user),
):
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="not found")
    log = wp_sync.publish_product(db, product, user_id=admin.id)
    return RedirectResponse(
        url=f"/product-assets/{product.id}?sync={log.status}",
        status_code=303,
    )


@router.post("/product-assets/{product_id}/wp-sync-log/{log_id}/retry")
def wp_retry(
    product_id: int,
    log_id: int,
    db: Session = Depends(get_db),
    admin=Depends(get_admin_user),
):
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="not found")
    try:
        log = wp_sync.retry_log(db, log_id, user_id=admin.id)
    except wp_sync.WpSyncError:
        return RedirectResponse(
            url=f"/product-assets/{product.id}?sync=failed", status_code=303
        )
    return RedirectResponse(
        url=f"/product-assets/{product.id}?sync={log.status}",
        status_code=303,
    )
