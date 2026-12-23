"""Product assets service — storage, versioning, completeness.

Files live under ``UPLOADS_DIR/product-assets/<product_id>/``; the DB
stores only the relative path. Downloads go through the authenticated
route in app/routers/product_assets.py, never a public /uploads link.

Versioning rule: a new upload supersedes the current file in the same
group — datasheets group by product, certificates by product +
cert_type, other files by product + normalized title (so two unrelated
"other" documents do not hide each other). Superseded rows keep
``is_current=False`` and stay downloadable from the history list.
"""

import os
import re
from datetime import date, datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import settings
from app.models import Product
from app.models.product_asset import (
    TRACKED_CERT_TYPES,
    CertificateType,
    ProductAsset,
    ProductAssetType,
)
from app.services.library import resolve_upload_path

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
EXPIRING_WINDOW_DAYS = 90

# Whitelist: PDF datasheets/certificates plus common scan image types.
# Executables and scripts are refused by not being on the list.
_ALLOWED = {
    "pdf": "application/pdf",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "tif": "image/tiff",
    "tiff": "image/tiff",
}

# Magic-byte prefixes per extension family, so a renamed executable
# cannot pass as a PDF/scan.
_MAGIC = {
    "pdf": (b"%PDF-",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "png": (b"\x89PNG\r\n\x1a\n",),
    "gif": (b"GIF87a", b"GIF89a"),
    "bmp": (b"BM",),
    "tif": (b"II*\x00", b"MM\x00*"),
    "tiff": (b"II*\x00", b"MM\x00*"),
}


def uploads_dir() -> Path:
    return Path(settings.uploads_dir)


def _ext_of(filename: str) -> str:
    name = (filename or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _safe_name(name: str) -> str:
    """Clean a user-supplied filename for disk storage."""
    name = (name or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if ord(c) >= 0x20 and c != "\x7f")
    name = re.sub(r"\s+", " ", name).strip()
    return name or "file"


def validate_upload(filename: str, data: bytes) -> str | None:
    """Error message when an upload is refused, else None."""
    if not data:
        return "空文件不能上传"
    if len(data) > MAX_UPLOAD_BYTES:
        return f"文件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB 上限"
    ext = _ext_of(filename)
    if ext not in _ALLOWED:
        return "只支持 PDF 和常见图片扫描件（JPG/PNG/WebP/GIF/BMP/TIFF）"
    if ext == "webp":
        if not (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
            return "文件内容与扩展名不符，已拒绝"
    elif not any(data.startswith(magic) for magic in _MAGIC[ext]):
        return "文件内容与扩展名不符，已拒绝"
    return None


def _group_query(db: Session, product_id: int, asset_type, cert_type, title: str):
    """Current rows in the same version group as a new upload."""
    query = db.query(ProductAsset).filter(
        ProductAsset.product_id == product_id,
        ProductAsset.asset_type == asset_type,
        ProductAsset.is_current == True,  # noqa: E712
    )
    if asset_type == ProductAssetType.CERTIFICATE:
        query = query.filter(ProductAsset.cert_type == cert_type)
    elif asset_type == ProductAssetType.OTHER:
        # Other documents version by title; compare normalized in
        # Python so case/whitespace differences still match.
        wanted = " ".join((title or "").split()).casefold()
        rows = [
            row
            for row in query.order_by(
                ProductAsset.created_at.desc(), ProductAsset.id.desc()
            ).all()
            if " ".join((row.title or "").split()).casefold() == wanted
        ]
        return rows
    return query.order_by(ProductAsset.created_at.desc(), ProductAsset.id.desc()).all()


def store_asset(
    db: Session,
    product: Product,
    data: bytes,
    filename: str,
    asset_type: str,
    cert_type: str = "",
    title: str = "",
    version: str = "",
    issued_date: date | None = None,
    expiry_date: date | None = None,
    notes: str = "",
    uploaded_by: int | None = None,
) -> tuple[ProductAsset | None, str | None]:
    """Validate, write to disk and insert a ProductAsset row.

    Returns (asset, None) on success or (None, error). The previous
    current version in the same group is marked not-current and linked
    via ``supersedes_id`` in the same transaction.
    """
    try:
        kind = ProductAssetType((asset_type or "").strip())
    except ValueError:
        return None, f"资料类型不对：{asset_type}"
    cert = None
    if kind == ProductAssetType.CERTIFICATE:
        raw = (cert_type or "").strip()
        cert = next((c for c in CertificateType if c.value == raw), None)
        if cert is None:
            return None, "证书必须选择证书类型（ISO/CE/FCC/RoHS/UN38.3/其他）"
    if issued_date and expiry_date and expiry_date < issued_date:
        return None, "有效期不能早于签发日期"
    error = validate_upload(filename, data)
    if error:
        return None, error

    original = _safe_name(filename)
    clean_title = " ".join((title or "").split()).strip()[:255]
    if not clean_title:
        clean_title = original.rsplit(".", 1)[0][:255] or original

    dest_dir = uploads_dir() / "product-assets" / str(product.id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
    stored = f"{stamp}_{original}"
    rel_path = f"product-assets/{product.id}/{stored}"
    dest = uploads_dir() / rel_path
    dest.write_bytes(data)
    os.chmod(dest, 0o644)

    previous = _group_query(db, product.id, kind, cert, clean_title)
    asset = ProductAsset(
        product_id=product.id,
        asset_type=kind,
        cert_type=cert,
        title=clean_title,
        stored_path=rel_path,
        original_filename=original[:255],
        file_size=len(data),
        mime=_ALLOWED[_ext_of(original)],
        version=(version or "").strip()[:100],
        issued_date=issued_date,
        expiry_date=expiry_date,
        is_current=True,
        supersedes_id=previous[0].id if previous else None,
        notes=(notes or "").strip(),
        uploaded_by=uploaded_by,
    )
    for old in previous:
        old.is_current = False
    db.add(asset)
    try:
        db.commit()
    except Exception:
        db.rollback()
        try:
            dest.unlink()
        except OSError:
            pass
        return None, "保存失败，请重试"
    db.refresh(asset)
    return asset, None


def asset_path(asset: ProductAsset) -> Path:
    """On-disk path for an asset, refusing paths outside uploads."""
    return resolve_upload_path(asset.stored_path)


def read_asset_bytes(asset: ProductAsset) -> bytes:
    path = asset_path(asset)
    if not path.is_file():
        raise FileNotFoundError(asset.stored_path)
    return path.read_bytes()


def product_asset_file_paths(product: Product) -> list[Path]:
    """On-disk paths of a product's asset files (collect BEFORE the
    row delete so files are only unlinked after the transaction
    commits — a failed delete must not orphan the rows)."""
    paths = []
    for asset in list(product.assets or []):
        try:
            paths.append(asset_path(asset))
        except ValueError:
            pass
    return paths


def delete_files(paths) -> None:
    """Best-effort unlink; call only after the DB commit succeeded."""
    for path in paths:
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass


def delete_product_asset_files(product: Product) -> None:
    """Best-effort file cleanup (legacy helper; prefer collecting
    paths and deleting after commit)."""
    delete_files(product_asset_file_paths(product))


def assets_for_product(db: Session, product_id: int) -> list[ProductAsset]:
    return (
        db.query(ProductAsset)
        .filter(ProductAsset.product_id == product_id)
        .order_by(
            ProductAsset.is_current.desc(),
            ProductAsset.created_at.desc(),
            ProductAsset.id.desc(),
        )
        .all()
    )


def current_assets(
    db: Session,
    product_ids: list[int] | None = None,
    types: tuple[ProductAssetType, ...] | None = None,
) -> list[ProductAsset]:
    query = db.query(ProductAsset).filter(
        ProductAsset.is_current == True  # noqa: E712
    )
    if product_ids is not None:
        if not product_ids:
            return []
        query = query.filter(ProductAsset.product_id.in_(product_ids))
    if types:
        query = query.filter(ProductAsset.asset_type.in_(types))
    return query.order_by(
        ProductAsset.product_id.asc(),
        ProductAsset.asset_type.asc(),
        ProductAsset.cert_type.asc(),
        ProductAsset.title.asc(),
    ).all()


def completeness_for(product: Product, assets: list[ProductAsset],
                     today: date | None = None) -> dict:
    """Completeness summary from a product's CURRENT assets only."""
    today = today or date.today()
    current = [a for a in assets if a.is_current]
    datasheet = next(
        (a for a in current if a.asset_type == ProductAssetType.DATASHEET),
        None,
    )
    certs = {}
    for cert_type in TRACKED_CERT_TYPES:
        asset = next(
            (
                a
                for a in current
                if a.asset_type == ProductAssetType.CERTIFICATE
                and a.cert_type == cert_type
            ),
            None,
        )
        certs[cert_type] = {
            "asset": asset,
            "status": asset.expiry_status(today) if asset else "missing",
        }
    expired = [a for a in current if a.expiry_status(today) == "expired"]
    expiring = [a for a in current if a.expiry_status(today) == "expiring"]
    return {
        "datasheet": datasheet,
        "certs": certs,
        "certs_present": sum(1 for c in certs.values() if c["asset"]),
        "certs_total": len(TRACKED_CERT_TYPES),
        "expired": expired,
        "expiring": expiring,
        "specs_filled": product.specs_filled,
        # Category/group-aware denominator (see Product.specs_total):
        # presenters are not penalized for empty AIO fields or vice versa.
        "specs_total": product.specs_total,
        "wp_bound": product.wp_bound,
    }


def completeness_map(
    db: Session, products: list[Product], today: date | None = None
) -> dict[int, dict]:
    """Completeness for many products with one assets query."""
    if not products:
        return {}
    rows = current_assets(db, [p.id for p in products])
    by_product: dict[int, list[ProductAsset]] = {p.id: [] for p in products}
    for row in rows:
        by_product.setdefault(row.product_id, []).append(row)
    return {
        p.id: completeness_for(p, by_product.get(p.id, []), today=today)
        for p in products
    }


def current_asset_groups(
    db: Session,
    product_ids: list[int] | None = None,
    types: tuple[ProductAssetType, ...] | None = None,
) -> list[dict]:
    """Current assets grouped by product, for quote/mail pickers."""
    rows = current_assets(db, product_ids, types=types)
    if not rows:
        return []
    products = {
        p.id: p
        for p in db.query(Product)
        .filter(Product.id.in_({r.product_id for r in rows}))
        .all()
    }
    groups: dict[int, dict] = {}
    for row in rows:
        product = products.get(row.product_id)
        if product is None:
            continue
        group = groups.setdefault(
            product.id, {"product": product, "assets": []}
        )
        group["assets"].append(row)
    return [groups[key] for key in sorted(groups, key=lambda pid: groups[pid]["product"].name)]
