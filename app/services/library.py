"""Document library — file storage for the central library.

Files live on disk under UPLOADS_DIR (a bind-mounted volume, same
root the sourcing image rehosting uses); only relative paths are
stored in the `documents` table. This service is the one place that
touches the filesystem for library files, so the traversal and
validation rules live here, not in the router.

Rules (carried over from the old crm-hooks library):
- One file at most 8 MB.
- Executable / script suffixes are refused (same blocklist the old
  library used).
- Filenames are cleaned (path separators and control characters
  stripped, Chinese kept) and stored with a YYYYMMDDHHMMSS_ prefix,
  like the old library — collisions get a -2 / -3 suffix.
- A stored path must always resolve inside the uploads directory;
  anything else is refused, never served.
"""

import hashlib
import io
import mimetypes
import os
import re
from datetime import datetime
from pathlib import Path

from PIL import Image
from sqlalchemy.orm import Session

from app.config import settings
from app.models.document import Document, DocumentCategory

MAX_UPLOAD_BYTES = 8 * 1024 * 1024

# Same blocklist the old crm-hooks library enforced on upload.
BLOCKED_EXTS = {
    "exe", "com", "bat", "cmd", "sh", "php", "py", "js", "html", "htm",
    "jar", "apk", "msi", "ps1", "vbs",
}

# Image formats we read dimensions for. Other files store
# width/height as NULL — the list page shows them only when present.
_IMAGE_EXTS = {"webp", "jpg", "jpeg", "png", "gif", "bmp", "avif", "tif", "tiff"}


def uploads_dir() -> Path:
    return Path(settings.uploads_dir)


def _safe_name(name: str) -> str:
    """Clean a user-supplied filename: no path separators, no control
    characters, everything else (including Chinese) kept."""
    name = (name or "").strip().replace("\\", "/")
    name = name.rsplit("/", 1)[-1]
    name = "".join(c for c in name if ord(c) >= 0x20 and c != "\x7f")
    name = re.sub(r"\s+", " ", name).strip()
    return name or "file"


def _ext_of(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def validate_upload(filename: str, size: int) -> str | None:
    """Error message when an upload is refused, else None."""
    if size <= 0:
        return "空文件不能上传"
    if size > MAX_UPLOAD_BYTES:
        return f"文件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB 上限"
    if _ext_of(filename) in BLOCKED_EXTS:
        return f".{_ext_of(filename)} 类型的文件不允许上传"
    return None


def image_dimensions(data: bytes) -> tuple[int | None, int | None]:
    """Pixel size of an image file, or (None, None) when it is not one."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            return int(img.size[0]), int(img.size[1])
    except Exception:
        return None, None


def resolve_upload_path(rel_path: str) -> Path:
    """Resolve a stored relative path inside the uploads directory.

    Raises ValueError when the path would escape the uploads root
    (stored `..` segments, absolute paths, symlinks out) — the caller
    turns that into a 404, never serves the file.
    """
    # Check the raw value first: stripping slashes before the check
    # would turn an absolute path into a relative one and let it pass.
    raw = (rel_path or "").replace("\\", "/")
    if not raw or raw.startswith("/") or ".." in Path(raw).parts:
        raise ValueError(f"非法的文件路径：{rel_path!r}")
    rel = raw.strip("/")
    if not rel:
        raise ValueError(f"非法的文件路径：{rel_path!r}")
    root = uploads_dir().resolve()
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"文件路径超出上传目录：{rel_path!r}")
    return target


def media_type_for(filename: str) -> str:
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def _stored_name(category: str, filename: str, dest_dir: Path) -> str:
    """Timestamp-prefixed stored name; -2 / -3 suffix on collision."""
    base = _safe_name(filename)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    candidate = f"{stamp}_{base}"
    if not (dest_dir / candidate).exists():
        return candidate
    stem, dot, ext = base.rpartition(".")
    n = 2
    while True:
        name = f"{stamp}_{stem}-{n}.{ext}" if dot else f"{stamp}_{base}-{n}"
        if not (dest_dir / name).exists():
            return name
        n += 1


def store_upload(
    db: Session,
    data: bytes,
    filename: str,
    category: str,
    note: str,
) -> tuple[Document | None, str | None]:
    """Validate, write to disk and insert the Document row.

    Returns (document, None) on success or (None, error message) when
    the upload is refused. The file and the row are written together:
    a row is never created for a file that failed to land on disk.
    """
    try:
        cat = DocumentCategory(category)
    except ValueError:
        return None, f"分类不对：{category}"
    error = validate_upload(filename, len(data))
    if error:
        return None, error
    dest_dir = uploads_dir() / cat.value
    dest_dir.mkdir(parents=True, exist_ok=True)
    stored = _stored_name(cat.value, filename, dest_dir)
    rel_path = f"{cat.value}/{stored}"
    dest = uploads_dir() / rel_path
    dest.write_bytes(data)
    os.chmod(dest, 0o644)
    width, height = (None, None)
    if _ext_of(stored) in _IMAGE_EXTS:
        width, height = image_dimensions(data)
    doc = Document(
        category=cat,
        name=_safe_name(filename),
        filename=stored,
        path=rel_path,
        note=(note or "")[:500],
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        width=width,
        height=height,
        uploaded_at=datetime.utcnow(),
    )
    db.add(doc)
    try:
        db.commit()
    except Exception:
        # A duplicate SHA-256 (or legacy constraint) means the same
        # file is already in the library: drop the copy we just wrote.
        db.rollback()
        try:
            dest.unlink()
        except OSError:
            pass
        return None, "这个文件已经在文档库里了"
    db.refresh(doc)
    return doc, None


def delete_document(db: Session, doc: Document) -> None:
    """Remove a library row and its file from disk.

    A missing file is fine (already gone); the row is deleted either
    way. The caller checks admin rights before calling this.
    """
    try:
        path = resolve_upload_path(doc.path)
        if path.is_file():
            path.unlink()
    except (ValueError, OSError):
        pass
    db.delete(doc)
    db.commit()


def list_documents(
    db: Session,
    category: str = "",
    q: str = "",
    note: str = "",
):
    """Filtered library query, newest upload first.

    Category is one of the three DocumentCategory values ("" = all);
    q matches name or note case-insensitively; note filters one
    product group exactly.
    """
    query = db.query(Document)
    if category:
        try:
            query = query.filter(Document.category == DocumentCategory(category))
        except ValueError:
            return query.filter(False)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Document.name.ilike(like)) | (Document.note.ilike(like))
        )
    if note:
        query = query.filter(Document.note == note)
    return query.order_by(Document.uploaded_at.desc(), Document.id.desc())


def note_groups(db: Session, category: str = "") -> list[str]:
    """Distinct non-empty note values (product groups) for the filter
    chips, in first-use order."""
    query = db.query(Document.note).filter(Document.note != "")
    if category:
        try:
            query = query.filter(
                Document.category == DocumentCategory(category)
            )
        except ValueError:
            return []
    seen: list[str] = []
    for (value,) in query.order_by(Document.id.asc()).all():
        if value not in seen:
            seen.append(value)
    return seen
