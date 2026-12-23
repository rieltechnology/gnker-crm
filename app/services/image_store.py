"""Rehosted product images — download once, serve from our own domain.

A collected item's images start life as remote URLs (whatever the
marketplace serves). The worker downloads each one in the background
into UPLOADS_DIR and the app serves it at
UPLOADS_BASE_URL + /uploads/<relative path>. The DB only stores the
relative path, so the domain can change without rewriting rows.

Rules (see the sourcing-six-platforms plan):
- Download never blocks collection: the collect endpoint only enqueues
  pending rows; the worker downloads them on its own cycle.
- One row per (item, source_url) — dedup by URL inside an item.
- At most 10 images per item, at most 10 MB per image (over that the
  original could not be uploaded to the platforms anyway).
- Formats the marketplaces reject (WebP, AVIF, BMP, TIFF — none of the
  ten export platforms accept them) get a JPG derivative next to the
  original; exports prefer the derivative when the source was WebP.
- A failed download keeps the remote URL as the fallback: exports use
  it and say so instead of breaking. Failed rows are retried up to 3
  times (once per worker cycle).
- Storage cap (default 20 GB, UPLOADS_CAP_GB): at 80% the worker logs a
  warning; at the cap it stops downloading (collection keeps working,
  images stay remote + pending). The cap is enforced on the DB-side
  byte total of successfully stored images.
- Deleting an item deletes its files too (see delete_item_files).
"""

import io
import os
from datetime import datetime
from pathlib import Path

import httpx
from PIL import Image
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import SourcingImage, SourcingItem
from app.services.security_guards import (
    clean_http_url,
    validate_public_http_url,
)

MAX_IMAGES_PER_ITEM = 10
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_RETRIES = 3
WARN_FRACTION = 0.8

# Formats the ten export platforms accept as upload images. Anything
# else gets a JPG derivative (and exports use the derivative).
ACCEPTED_FORMATS = {"JPEG", "PNG", "GIF"}

_FORMAT_TO_EXT = {
    "JPEG": "jpg",
    "PNG": "png",
    "WEBP": "webp",
    "GIF": "gif",
    "AVIF": "avif",
    "BMP": "bmp",
    "TIFF": "tif",
}

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


def uploads_dir() -> Path:
    """Filesystem root for stored images (inside the container)."""
    return Path(settings.uploads_dir)


def public_url(local_path: str) -> str:
    """Public HTTPS URL for a stored relative path."""
    base = (settings.uploads_base_url or "").rstrip("/")
    if base:
        return f"{base}/uploads/{local_path}"
    return f"/uploads/{local_path}"


def _safe_segment(value: str, fallback: str) -> str:
    """A path segment that cannot escape the uploads dir."""
    cleaned = "".join(c for c in (value or "") if c.isalnum() or c in "-_")
    return cleaned or fallback


def _is_already_local(url: str) -> bool:
    """True when the URL already points at our own uploads (nothing to do)."""
    base = (settings.uploads_base_url or "").rstrip("/")
    if base and url.startswith(base + "/uploads/"):
        return True
    return url.startswith("/uploads/")


def enqueue_images(db: Session, item: SourcingItem) -> int:
    """Create pending SourcingImage rows for an item's new remote URLs.

    Idempotent: URLs that already have a row (any status) are skipped,
    and URLs that already point at our uploads are skipped. Returns the
    number of rows created.
    """
    existing = {
        r.source_url
        for r in db.query(SourcingImage)
        .filter(SourcingImage.sourcing_item_id == item.id)
        .all()
    }
    created = 0
    for idx, url in enumerate((item.images or [])[:MAX_IMAGES_PER_ITEM], start=1):
        url = (url or "").strip()
        if not url or url in existing or _is_already_local(url):
            continue
        if clean_http_url(url) is None:
            continue  # javascript:/data:/etc. never enter the store
        db.add(
            SourcingImage(
                sourcing_item_id=item.id,
                source_url=url,
                position=idx,
                status="pending",
            )
        )
        existing.add(url)
        created += 1
    if created:
        db.commit()
    return created


def storage_usage(db: Session) -> dict:
    """Rehosted storage totals (DB-side byte sum of ok images)."""
    total_bytes, file_count = (
        db.query(
            func.coalesce(func.sum(SourcingImage.bytes), 0),
            func.count(SourcingImage.id),
        )
        .filter(SourcingImage.status == "ok")
        .one()
    )
    item_count = (
        db.query(func.count(func.distinct(SourcingImage.sourcing_item_id)))
        .filter(SourcingImage.status == "ok")
        .scalar()
    )
    cap_bytes = int(float(settings.uploads_cap_gb) * 1024**3)
    total_bytes = int(total_bytes or 0)
    pct = (total_bytes / cap_bytes * 100.0) if cap_bytes else 0.0
    return {
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / 1024**2, 1),
        "file_count": int(file_count or 0),
        "item_count": int(item_count or 0),
        "cap_bytes": cap_bytes,
        "cap_gb": float(settings.uploads_cap_gb),
        "pct": round(pct, 1),
        "warn": pct >= WARN_FRACTION * 100.0,
        "over_cap": bool(cap_bytes) and total_bytes >= cap_bytes,
    }


def _download_bytes(url: str, max_bytes: int = MAX_IMAGE_BYTES) -> bytes:
    """Stream-download with a hard size cap. Raises on HTTP errors.

    SSRF guard: the target (and every redirect hop) must resolve to
    public addresses only — private/loopback/link-local/reserved
    targets are refused before any request is made.
    """
    from urllib.parse import urljoin

    headers = {"User-Agent": _USER_AGENT}
    current = validate_public_http_url(url)
    for _hop in range(6):
        with httpx.stream(
            "GET", current, headers=headers, timeout=30,
            follow_redirects=False,
        ) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                location = (getattr(resp, "headers", None) or {}).get(
                    "location", ""
                )
                if not location:
                    raise ValueError("图片链接重定向缺少目标地址")
                current = validate_public_http_url(urljoin(current, location))
                continue
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes(65536):
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(
                        f"图片超过 {max_bytes // (1024 * 1024)}MB 上限，跳过转存"
                    )
                chunks.append(chunk)
            return b"".join(chunks)
    raise ValueError("图片链接重定向次数过多")


def _download_one(db: Session, row: SourcingImage) -> None:
    """Download one pending row and fill in its stored copy."""
    item = db.get(SourcingItem, row.sourcing_item_id)
    data = _download_bytes(row.source_url)
    try:
        img = Image.open(io.BytesIO(data))
        fmt = (img.format or "").upper()
        width, height = img.size
    except Exception as exc:
        raise ValueError(f"不是有效图片：{exc}") from exc
    ext = _FORMAT_TO_EXT.get(fmt)
    if not ext:
        raise ValueError(f"不支持的图片格式：{fmt or '未知'}")
    segment = _safe_segment(
        item.sku if item else "", f"item-{row.sourcing_item_id}"
    )
    rel_dir = Path("sourcing") / segment
    dest_dir = uploads_dir() / rel_dir
    dest_dir.mkdir(parents=True, exist_ok=True)
    rel_path = str(rel_dir / f"{row.position}.{ext}")
    dest = uploads_dir() / rel_path
    dest.write_bytes(data)
    os.chmod(dest, 0o644)
    row.local_path = rel_path
    row.content_type = f"image/{'jpeg' if ext == 'jpg' else ext}"
    row.width = int(width)
    row.height = int(height)
    row.bytes = len(data)
    row.derivative_path = ""
    if fmt not in ACCEPTED_FORMATS:
        # Marketplaces reject this format: generate a JPG derivative
        # next to the original; exports use it when the source was WebP.
        try:
            rgb = img.convert("RGB")
            d_rel = str(rel_dir / f"{row.position}.jpg")
            d_dest = uploads_dir() / d_rel
            rgb.save(d_dest, "JPEG", quality=88)
            os.chmod(d_dest, 0o644)
            row.derivative_path = d_rel
        except Exception as exc:  # non-fatal: keep the original, export warns
            print(f"[images] derivative failed for {row.source_url}: {exc}", flush=True)
    row.status = "ok"
    row.error = ""
    row.downloaded_at = datetime.utcnow()
    db.add(row)
    db.commit()


def download_pending(db: Session, limit: int = 20) -> dict:
    """Worker entry: download due image rows (pending + failed < 3 tries).

    Never raises: a single bad image must not break mail sync or the
    workflow run in the same worker cycle.
    """
    stats = {
        "checked": 0,
        "downloaded": 0,
        "failed": 0,
        "stopped_by_cap": False,
    }
    usage = storage_usage(db)
    if usage["over_cap"]:
        print(
            f"[images] 转存用量 {usage['total_mb']}MB 已达上限 "
            f"{usage['cap_gb']}G，停止下载（采集不受影响）",
            flush=True,
        )
        stats["stopped_by_cap"] = True
        return stats
    if usage["warn"]:
        print(
            f"[images] 转存用量 {usage['total_mb']}MB，已达上限的 "
            f"{usage['pct']}%，请留意扩容或清理",
            flush=True,
        )
    rows = (
        db.query(SourcingImage)
        .filter(
            SourcingImage.status.in_(["pending", "failed"]),
            SourcingImage.attempts < MAX_RETRIES,
        )
        .order_by(SourcingImage.id.asc())
        .limit(limit)
        .all()
    )
    for row in rows:
        if storage_usage(db)["over_cap"]:
            stats["stopped_by_cap"] = True
            break
        stats["checked"] += 1
        row.attempts += 1
        db.add(row)
        db.commit()
        try:
            _download_one(db, row)
            stats["downloaded"] += 1
        except Exception as exc:
            row.status = "failed"
            row.error = str(exc)[:300]
            db.add(row)
            db.commit()
            stats["failed"] += 1
            print(f"[images] failed {row.source_url}: {exc}", flush=True)
    return stats


def export_image_urls(
    db: Session, item: SourcingItem, target_platform: str = ""
) -> tuple[list, list]:
    """Best URL per image for an export file, in the item's image order.

    Prefers the rehosted link; a WebP source uses its JPG derivative
    when one exists. A failed / still-pending download falls back to
    the remote URL and produces a warning (the export is never blocked
    by an image). Rows that never existed (items created before this
    feature) fall back silently.
    """
    rows = {
        r.source_url: r
        for r in db.query(SourcingImage)
        .filter(SourcingImage.sourcing_item_id == item.id)
        .all()
    }
    urls: list[str] = []
    warnings: list[str] = []
    for remote in item.images or []:
        row = rows.get(remote)
        if row is not None and row.status == "ok" and row.local_path:
            if row.derivative_path:
                urls.append(public_url(row.derivative_path))
            else:
                urls.append(public_url(row.local_path))
            if (
                (row.content_type or "").lower() == "image/webp"
                and not row.derivative_path
            ):
                warnings.append(
                    f"SKU {item.sku}：图片是 WebP 格式，{target_platform or '目标平台'}"
                    "不接受，且 JPG 衍生图生成失败，上传时请换一张图"
                )
        elif row is not None and row.status == "failed":
            urls.append(remote)
            warnings.append(
                f"SKU {item.sku}：图片转存失败（{row.error or '下载失败'}），"
                "导出用原链接"
            )
        else:
            urls.append(remote)
            if row is not None and row.status == "pending":
                warnings.append(
                    f"SKU {item.sku}：图片还在转存中，导出用原链接"
                )
    return urls, warnings


def delete_item_files(db: Session, item: SourcingItem) -> None:
    """Delete an item's rehosted files from disk.

    Call before db.delete(item): the DB rows cascade away with the
    item, but the files need explicit removal. Missing files are fine.
    """
    rows = (
        db.query(SourcingImage)
        .filter(SourcingImage.sourcing_item_id == item.id)
        .all()
    )
    removed_dirs: set[Path] = set()
    for row in rows:
        for rel in (row.local_path, row.derivative_path):
            if not rel:
                continue
            try:
                path = uploads_dir() / rel
                if path.is_file():
                    path.unlink()
                    removed_dirs.add(path.parent)
            except OSError:
                pass
    for directory in removed_dirs:
        try:
            directory.rmdir()  # only when empty
        except OSError:
            pass
