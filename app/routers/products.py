"""Products — the sellable catalogue (list, create, edit, delete).

Products are picked as line items on quotes; picking one pre-fills its
default unit price, which the quote can still override per line.
"""

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Product, QuoteLineItem
from app.rendering import templates
from app.models.product import SPEC_FIELDS
from app.routers.common import page_ctx, paginate_query, parse_decimal, parse_int
from app.services.auth import get_manager_or_admin
from app.services.product_assets import delete_files, product_asset_file_paths

router = APIRouter(tags=["products"])


def _serialize(p: Product) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "sku": p.sku,
        "category": p.category,
        "spec": p.spec,
        "unit": p.unit,
        "default_price": float(p.default_price) if p.default_price is not None else None,
        "currency": p.currency,
        "notes": p.notes,
        "wp_page_id": p.wp_page_id,
        "wp_slug": p.wp_slug,
        **{attr: getattr(p, attr) for attr, _label, _kind in SPEC_FIELDS},
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def _apply_master_data(product: Product, payload: dict) -> None:
    """Optional website binding + structured specs from an API payload."""
    if "wp_page_id" in payload:
        product.wp_page_id = parse_int(str(payload.get("wp_page_id") or ""))
    if "wp_slug" in payload:
        product.wp_slug = (payload.get("wp_slug") or "").strip().strip("/")[:255]
    for attr, _label, kind in SPEC_FIELDS:
        if attr not in payload:
            continue
        if attr == "moq":
            product.moq = parse_int(str(payload.get("moq") or ""))
        else:
            value = str(payload.get(attr) or "").strip()
            if kind != "textarea":
                length = getattr(Product.__table__.c[attr].type, "length", None)
                value = value[: length or 255]
            setattr(product, attr, value)


def _apply_filters(db: Session, q: str | None, category: str | None):
    query = db.query(Product)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Product.name.ilike(like)) | (Product.sku.ilike(like))
        )
    if category:
        query = query.filter(Product.category == category)
    return query.order_by(Product.name.asc())


# ---- Pages ----

@router.get("/products")
def list_page(
    request: Request,
    q: str | None = None,
    category: str | None = None,
    error: str = "",
    db: Session = Depends(get_db),
):
    pagination = paginate_query(_apply_filters(db, q, category), request)
    products = pagination.items
    categories = sorted({p.category for p in db.query(Product).all() if p.category})
    return templates.TemplateResponse(
        request,
        "products/list.html",
        page_ctx(
            request,
            "products",
            products=products,
            pagination=pagination,
            categories=categories,
            q=q or "",
            category=category or "",
            error=error,
        ),
    )


def _quote_ref_count(db, product_id) -> int:
    return (db.query(QuoteLineItem)
            .filter(QuoteLineItem.product_id == product_id).count())


@router.get("/products/new")
def new_page(request: Request, _mgr=Depends(get_manager_or_admin)):
    return templates.TemplateResponse(
        request, "products/form.html", page_ctx(request, "products", product=None, error="")
    )


@router.post("/products/new")
def create_page(
    request: Request,
    name: str = Form(...),
    sku: str = Form(...),
    category: str = Form(""),
    spec: str = Form(""),
    unit: str = Form("pc"),
    default_price: str = Form(""),
    currency: str = Form("USD"),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    _mgr=Depends(get_manager_or_admin),
):
    sku = sku.strip()
    if db.query(Product).filter(Product.sku == sku).first():
        return templates.TemplateResponse(
            request,
            "products/form.html",
            page_ctx(request, "products", product=None, error=f"SKU {sku} 已存在"),
            status_code=400,
        )
    product = Product(
        name=name.strip(),
        sku=sku,
        category=category.strip(),
        spec=spec.strip(),
        unit=(unit or "pc").strip()[:20],
        default_price=parse_decimal(default_price),
        currency=(currency or "USD").strip().upper()[:3],
        notes=notes.strip(),
    )
    db.add(product)
    db.commit()
    return RedirectResponse(url="/products", status_code=303)


@router.get("/products/{product_id}/edit")
def edit_page(request: Request, product_id: int, db: Session = Depends(get_db),
              _mgr=Depends(get_manager_or_admin)):
    product = db.get(Product, product_id)
    if product is None:
        return RedirectResponse(url="/products", status_code=303)
    return templates.TemplateResponse(
        request,
        "products/form.html",
        page_ctx(request, "products", product=product, error=""),
    )


@router.post("/products/{product_id}/edit")
def update_page(
    request: Request,
    product_id: int,
    name: str = Form(...),
    sku: str = Form(...),
    category: str = Form(""),
    spec: str = Form(""),
    unit: str = Form("pc"),
    default_price: str = Form(""),
    currency: str = Form("USD"),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    _mgr=Depends(get_manager_or_admin),
):
    product = db.get(Product, product_id)
    if product is None:
        return RedirectResponse(url="/products", status_code=303)
    sku = sku.strip()
    dup = (db.query(Product)
           .filter(Product.sku == sku, Product.id != product_id).first())
    if dup is not None:
        return templates.TemplateResponse(
            request, "products/form.html",
            page_ctx(request, "products", product=product,
                     error=f"SKU {sku} 已存在"),
            status_code=400,
        )
    product.name = name.strip()
    product.sku = sku
    product.category = category.strip()
    product.spec = spec.strip()
    product.unit = (unit or "pc").strip()[:20]
    product.default_price = parse_decimal(default_price)
    product.currency = (currency or "USD").strip().upper()[:3]
    product.notes = notes.strip()
    db.commit()
    return RedirectResponse(url="/products", status_code=303)


@router.post("/products/{product_id}/delete")
def delete_page(product_id: int, db: Session = Depends(get_db),
                _mgr=Depends(get_manager_or_admin)):
    from urllib.parse import quote as _uq

    product = db.get(Product, product_id)
    if product is not None:
        refs = _quote_ref_count(db, product_id)
        if refs:
            return RedirectResponse(
                url="/products?error=" + _uq(
                    f"产品「{product.name}」已被 {refs} 条报价明细引用，不能删除"),
                status_code=303)
        paths = product_asset_file_paths(product)
        db.delete(product)
        db.commit()
        delete_files(paths)
    return RedirectResponse(url="/products", status_code=303)


# ---- JSON API ----

@router.get("/api/products")
def api_list(
    q: str | None = None,
    category: str | None = None,
    db: Session = Depends(get_db),
):
    return [_serialize(p) for p in _apply_filters(db, q, category).all()]


@router.get("/api/products/{product_id}")
def api_get(product_id: int, db: Session = Depends(get_db)):
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="not found")
    return _serialize(product)


@router.post("/api/products", status_code=201)
def api_create(payload: dict, db: Session = Depends(get_db),
               _mgr=Depends(get_manager_or_admin)):
    if not (payload.get("name") or "").strip():
        raise HTTPException(status_code=400, detail="name is required")
    if not (payload.get("sku") or "").strip():
        raise HTTPException(status_code=400, detail="sku is required")
    if db.query(Product).filter(Product.sku == payload["sku"].strip()).first():
        raise HTTPException(status_code=400, detail="sku already exists")
    product = Product(
        name=payload["name"].strip(),
        sku=payload["sku"].strip(),
        category=(payload.get("category") or "").strip(),
        spec=(payload.get("spec") or "").strip(),
        unit=(payload.get("unit") or "pc").strip()[:20],
        default_price=parse_decimal(payload.get("default_price")),
        currency=(payload.get("currency") or "USD").strip().upper()[:3],
        notes=(payload.get("notes") or "").strip(),
    )
    _apply_master_data(product, payload)
    db.add(product)
    db.commit()
    db.refresh(product)
    return _serialize(product)


@router.put("/api/products/{product_id}")
def api_update(product_id: int, payload: dict, db: Session = Depends(get_db),
               _mgr=Depends(get_manager_or_admin)):
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="not found")
    if "sku" in payload:
        sku = (payload["sku"] or "").strip()
        dup = (db.query(Product)
               .filter(Product.sku == sku, Product.id != product_id).first())
        if dup is not None:
            raise HTTPException(status_code=400, detail=f"SKU {sku} 已存在")
    if "name" in payload:
        product.name = (payload["name"] or "").strip()
    if "sku" in payload:
        product.sku = (payload["sku"] or "").strip()
    if "category" in payload:
        product.category = (payload["category"] or "").strip()
    if "spec" in payload:
        product.spec = (payload["spec"] or "").strip()
    if "unit" in payload:
        product.unit = (payload["unit"] or "pc").strip()[:20]
    if "default_price" in payload:
        product.default_price = parse_decimal(payload.get("default_price"))
    if "currency" in payload:
        product.currency = (payload["currency"] or "USD").strip().upper()[:3]
    if "notes" in payload:
        product.notes = (payload["notes"] or "").strip()
    _apply_master_data(product, payload)
    db.commit()
    return _serialize(product)


@router.delete("/api/products/{product_id}")
def api_delete(product_id: int, db: Session = Depends(get_db),
               _mgr=Depends(get_manager_or_admin)):
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="not found")
    refs = _quote_ref_count(db, product_id)
    if refs:
        raise HTTPException(
            status_code=400,
            detail=f"产品已被 {refs} 条报价明细引用，不能删除")
    paths = product_asset_file_paths(product)
    db.delete(product)
    db.commit()
    delete_files(paths)
    return {"deleted": product_id}
