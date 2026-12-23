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
import secrets
from datetime import datetime
from pathlib import Path

from PIL import Image
from sqlalchemy import func as sa_func
from sqlalchemy.orm import Session

from app.config import settings
from app.models.document import Document, DocumentCategory, DocumentFolder
from app.services.image_store import public_url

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
    """Timestamp-prefixed stored name with a random suffix, so the
    hosted URL is not guessable from the upload time + filename.
    -2 / -3 suffix on the (now unlikely) collision."""
    base = _safe_name(filename)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    stem, dot, ext = base.rpartition(".")
    rand = secrets.token_hex(4)
    candidate = f"{stamp}_{stem}-{rand}.{ext}" if dot else f"{stamp}_{base}-{rand}"
    if not (dest_dir / candidate).exists():
        return candidate
    n = 2
    while True:
        name = (f"{stamp}_{stem}-{rand}-{n}.{ext}" if dot
                else f"{stamp}_{base}-{rand}-{n}")
        if not (dest_dir / name).exists():
            return name
        n += 1


def hosted_url(doc: Document) -> str:
    """Public HTTPS URL for a library file, built from the stored path.

    The URL comes from `doc.path` (e.g. products/20261125085953_...),
    never from the display name — a file renamed in the library keeps
    the same hosted link. UPLOADS_BASE_URL is the server's public base
    (https://crm.gnker.com); without it the URL is root-relative.
    """
    return public_url(doc.path)


def store_upload(
    db: Session,
    data: bytes,
    filename: str,
    category: str,
    note: str,
    folder_id: int | None = None,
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
    if folder_id is not None and db.get(DocumentFolder, folder_id) is None:
        return None, "文件夹不存在"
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
        folder_id=folder_id,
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
    folder: str = "",
):
    """Filtered library query, newest upload first.

    Category is one of the three DocumentCategory values ("" = all);
    q matches name or note case-insensitively; note filters one
    product group exactly; folder filters one folder ("" = all,
    "root" = unfiled files, otherwise a folder id).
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
    if folder:
        if folder == "root":
            query = query.filter(Document.folder_id.is_(None))
        else:
            try:
                folder_id = int(folder)
            except (TypeError, ValueError):
                return query.filter(False)
            query = query.filter(Document.folder_id == folder_id)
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


# ---- User-created folders ----

_MAX_FOLDER_NAME = 100


def _clean_folder_name(name: str) -> str:
    """A folder name is plain user text (never a filesystem path):
    strip it, collapse whitespace, cap the length."""
    cleaned = re.sub(r"\s+", " ", (name or "")).strip()
    return cleaned[:_MAX_FOLDER_NAME]


def _sibling_with_name(
    db: Session, name: str, parent_id: int | None, exclude_id: int | None = None
):
    """A folder with the same name under the same parent, if any
    (case-insensitive — "K500" and "k500" are the same folder to a
    user). `parent_id` None means a top-level folder."""
    query = db.query(DocumentFolder).filter(
        DocumentFolder.name.ilike(name)
    )
    if parent_id is None:
        query = query.filter(DocumentFolder.parent_id.is_(None))
    else:
        query = query.filter(DocumentFolder.parent_id == parent_id)
    if exclude_id is not None:
        query = query.filter(DocumentFolder.id != exclude_id)
    return query.first()


def create_folder(
    db: Session, name: str, parent_id: int | None = None
) -> tuple[DocumentFolder | None, str | None]:
    """Create a folder; returns (folder, None) or (None, error)."""
    cleaned = _clean_folder_name(name)
    if not cleaned:
        return None, "文件夹名不能为空"
    if len((name or "").strip()) > _MAX_FOLDER_NAME:
        return None, f"文件夹名不能超过 {_MAX_FOLDER_NAME} 个字"
    if parent_id is not None and db.get(DocumentFolder, parent_id) is None:
        return None, "父文件夹不存在"
    if _sibling_with_name(db, cleaned, parent_id) is not None:
        return None, f"同级已经有「{cleaned}」这个文件夹了"
    folder = DocumentFolder(
        name=cleaned, parent_id=parent_id, created_at=datetime.utcnow()
    )
    db.add(folder)
    db.commit()
    db.refresh(folder)
    return folder, None


def rename_folder(
    db: Session, folder: DocumentFolder, name: str
) -> str | None:
    """Rename a folder; returns an error message or None."""
    cleaned = _clean_folder_name(name)
    if not cleaned:
        return "文件夹名不能为空"
    if len((name or "").strip()) > _MAX_FOLDER_NAME:
        return f"文件夹名不能超过 {_MAX_FOLDER_NAME} 个字"
    if (
        _sibling_with_name(db, cleaned, folder.parent_id, exclude_id=folder.id)
        is not None
    ):
        return f"同级已经有「{cleaned}」这个文件夹了"
    folder.name = cleaned
    db.commit()
    return None


def delete_folder(db: Session, folder: DocumentFolder) -> str | None:
    """Delete a folder — only when it is empty.

    A folder holding files or subfolders is refused, with a message
    telling the user to move the files out first; nothing is ever
    deleted along with a folder.
    """
    if db.query(DocumentFolder).filter(
        DocumentFolder.parent_id == folder.id
    ).first() is not None:
        return "这个文件夹里还有子文件夹，先把子文件夹移走或删掉"
    if db.query(Document).filter(Document.folder_id == folder.id).first() is not None:
        return "这个文件夹里还有文件，先把文件移到别的的地方或根目录"
    db.delete(folder)
    db.commit()
    return None


def move_document(
    db: Session, doc: Document, folder_id: int | None
) -> str | None:
    """Move one file into a folder (None = root)."""
    if folder_id is not None and db.get(DocumentFolder, folder_id) is None:
        return "文件夹不存在"
    doc.folder_id = folder_id
    db.commit()
    return None


def move_documents(
    db: Session, doc_ids: list[int], folder_id: int | None
) -> tuple[int, str | None]:
    """Move several files into a folder (None = root).

    Returns (moved count, error). Unknown ids are skipped silently;
    a missing target folder aborts the whole move.
    """
    if folder_id is not None and db.get(DocumentFolder, folder_id) is None:
        return 0, "文件夹不存在"
    moved = 0
    for doc_id in doc_ids:
        doc = db.get(Document, doc_id)
        if doc is None:
            continue
        doc.folder_id = folder_id
        moved += 1
    db.commit()
    return moved, None


def folder_tree(db: Session) -> dict:
    """Nested folder tree for the list page sidebar.

    Returns {"tree": [nodes], "root_count": N} where each node is
    {"folder": DocumentFolder, "count": <direct file count>,
    "children": [nodes]}. Folders sort by name within each level;
    "root_count" is the number of files with no folder.
    """
    folders = (
        db.query(DocumentFolder).order_by(DocumentFolder.name.asc()).all()
    )
    counts: dict[int, int] = {}
    for folder_id, n in (
        db.query(Document.folder_id, sa_func.count(Document.id))
        .filter(Document.folder_id.is_not(None))
        .group_by(Document.folder_id)
        .all()
    ):
        counts[folder_id] = n
    root_count = (
        db.query(sa_func.count(Document.id))
        .filter(Document.folder_id.is_(None))
        .scalar()
        or 0
    )
    nodes: dict[int, dict] = {
        f.id: {"folder": f, "count": counts.get(f.id, 0), "children": []}
        for f in folders
    }
    tree: list[dict] = []
    for f in folders:
        if f.parent_id is None:
            tree.append(nodes[f.id])
        elif f.parent_id in nodes:
            nodes[f.parent_id]["children"].append(nodes[f.id])
    return {"tree": tree, "root_count": root_count}


def folder_options(db: Session) -> list[tuple[int, str]]:
    """Flat (id, display name) list for <select> controls, in tree
    order with indentation for nested folders."""
    out: list[tuple[int, str]] = []

    def walk(nodes, depth: int) -> None:
        for node in nodes:
            folder = node["folder"]
            prefix = "　" * depth + ("└ " if depth else "")
            out.append((folder.id, f"{prefix}{folder.name}"))
            walk(node["children"], depth + 1)

    walk(folder_tree(db)["tree"], 0)
    return out
