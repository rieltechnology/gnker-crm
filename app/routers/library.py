"""Document library — list page, JSON API, upload, preview, download,
delete, and the old-library compat redirect.

This is the library (files under UPLOADS_DIR, metadata in the
`documents` table). It is NOT the PI/contract module — those live in
app/routers/documents.py under /sales-docs and are untouched here.

All routes require a login (AuthMiddleware); delete additionally
requires an admin (the old library let anyone with the shared token
delete — that is deliberately tightened here).
"""

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.models.document import Document, DocumentCategory, DocumentFolder
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query
from app.services import library as library_service
from app.services.auth import get_admin_user, get_manager_or_admin

router = APIRouter(tags=["library"])

_CATEGORY_LABELS = {
    "": "全部",
    "documents": "文档",
    "quotes": "报价单",
    "products": "产品图片",
}


def _serialize(doc: Document) -> dict:
    return {
        "id": doc.id,
        "name": doc.name,
        "filename": doc.filename,
        "category": doc.category.value,
        "note": doc.note or "",
        "folder_id": doc.folder_id,
        "folder_name": doc.folder.name if doc.folder else "",
        "size_bytes": doc.size_bytes or 0,
        "width": doc.width,
        "height": doc.height,
        "sha256": (doc.sha256 or "")[:12],
        # ISO string: JSONResponse renders with stdlib json, which
        # cannot encode a datetime (that was a 500 on upload).
        "uploaded_at": doc.uploaded_at.isoformat() if doc.uploaded_at else None,
        "preview_url": f"/documents/files/{doc.id}",
        "download_url": f"/api/documents/{doc.id}/download",
        # Public hosted link, built from the stored path (never from
        # the display name — a renamed file keeps the same link).
        "hosted_url": library_service.hosted_url(doc),
    }


def _folder_json(folder: DocumentFolder) -> dict:
    return {
        "id": folder.id,
        "name": folder.name,
        "parent_id": folder.parent_id,
    }


@router.get("/documents")
def list_page(
    request: Request,
    category: str = "",
    q: str = "",
    note: str = "",
    folder: str = "",
    db: Session = Depends(get_db),
):
    # Only the file list pages — the folder tree, note groups and
    # grand total stay whole (they describe the library, not the page).
    pagination = paginate_query(
        library_service.list_documents(db, category, q, note, folder), request
    )
    docs = pagination.items
    tree = library_service.folder_tree(db)
    grand_total = db.query(Document).count()
    # The page gets ORM objects (the template formats uploaded_at
    # with the shanghai filter, which needs a datetime); the JSON API
    # gets serialized dicts.
    return templates.TemplateResponse(
        request,
        "documents/list.html",
        page_ctx(
            request,
            "documents",
            category=category,
            q=q,
            note=note,
            folder=folder,
            categories=[c.value for c in DocumentCategory],
            category_labels=_CATEGORY_LABELS,
            note_groups=library_service.note_groups(db, category),
            folder_tree=tree["tree"],
            root_count=tree["root_count"],
            grand_total=grand_total,
            folder_options=library_service.folder_options(db),
            # Helper the template calls as hosted_url(doc) — the public
            # link, built from the stored path (never the display name).
            hosted_url=library_service.hosted_url,
            documents=docs,
            pagination=pagination,
            total=pagination.total,
            is_admin=getattr(request.state, "user", None) is not None
            and request.state.user.is_admin,
        ),
    )


@router.get("/api/documents")
def api_list(
    category: str = "",
    q: str = "",
    note: str = "",
    folder: str = "",
    db: Session = Depends(get_db),
):
    docs = library_service.list_documents(db, category, q, note, folder).all()
    return {"documents": [_serialize(d) for d in docs], "total": len(docs)}


@router.get("/documents/{doc_id}")
def detail_page(
    request: Request,
    doc_id: int,
    db: Session = Depends(get_db),
):
    """Detail page: preview, metadata, hosted URL with copy button,
    folder move. Registered after /documents/files/{doc_id} so the
    literal "files" segment still wins for previews."""
    doc = db.get(Document, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="not found")
    return templates.TemplateResponse(
        request,
        "documents/detail.html",
        page_ctx(
            request,
            "documents",
            doc=doc,
            hosted_url=library_service.hosted_url(doc),
            category_labels=_CATEGORY_LABELS,
            folder_options=library_service.folder_options(db),
            is_admin=getattr(request.state, "user", None) is not None
            and request.state.user.is_admin,
        ),
    )


@router.get("/documents/files/{doc_id}")
def preview_file(doc_id: int, db: Session = Depends(get_db)):
    """Inline preview (for <img> and opening in a new tab)."""
    doc = db.get(Document, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="not found")
    try:
        path = library_service.resolve_upload_path(doc.path)
    except ValueError:
        raise HTTPException(status_code=404, detail="not found")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="file missing")
    # SVG can carry script: never serve it inline on our origin.
    # Force attachment + a sandbox CSP so a crafted SVG cannot run
    # in the CRM origin even if opened directly.
    name = (doc.filename or doc.name or "").lower()
    if name.endswith(".svg") or name.endswith(".svgz"):
        return FileResponse(
            path,
            media_type="image/svg+xml",
            filename=doc.name,
            content_disposition_type="attachment",
            headers={
                "Content-Security-Policy": "sandbox",
                "X-Content-Type-Options": "nosniff",
            },
        )
    return FileResponse(
        path,
        media_type=library_service.media_type_for(doc.filename),
        filename=doc.name,
        content_disposition_type="inline",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/api/documents/{doc_id}/download")
def download_file(doc_id: int, db: Session = Depends(get_db)):
    """Attachment download; the filename is the original display name."""
    doc = db.get(Document, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="not found")
    try:
        path = library_service.resolve_upload_path(doc.path)
    except ValueError:
        raise HTTPException(status_code=404, detail="not found")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="file missing")
    return FileResponse(
        path,
        media_type=library_service.media_type_for(doc.filename),
        filename=doc.name,
        content_disposition_type="attachment",
    )


@router.post("/api/documents/upload")
async def upload_file(
    file: UploadFile = File(...),
    category: str = Form("documents"),
    note: str = Form(""),
    folder_id: str = Form(""),
    db: Session = Depends(get_db),
):
    data = await file.read()
    target_folder = None
    if folder_id and folder_id != "root":
        try:
            target_folder = int(folder_id)
        except ValueError:
            return JSONResponse({"detail": "文件夹不对"}, status_code=400)
    doc, error = library_service.store_upload(
        db, data, file.filename or "file", category, note, target_folder
    )
    if error is not None:
        return JSONResponse({"detail": error}, status_code=400)
    return JSONResponse(_serialize(doc), status_code=201)


# ---- Folders ----


@router.get("/api/documents/folders")
def list_folders(db: Session = Depends(get_db)):
    """Flat folder list (id, name, parent) for selects and the tree."""
    tree = library_service.folder_tree(db)
    out: list[dict] = []

    def walk(nodes, depth: int) -> None:
        for node in nodes:
            item = _folder_json(node["folder"])
            item["depth"] = depth
            item["count"] = node["count"]
            out.append(item)
            walk(node["children"], depth + 1)

    walk(tree["tree"], 0)
    return {"folders": out, "root_count": tree["root_count"]}


@router.post("/api/documents/folders", status_code=201)
def create_folder(payload: dict, db: Session = Depends(get_db),
                  _mgr: User = Depends(get_manager_or_admin)):
    parent_id = payload.get("parent_id")
    if parent_id is not None:
        try:
            parent_id = int(parent_id)
        except (TypeError, ValueError):
            return JSONResponse({"detail": "父文件夹不对"}, status_code=400)
    folder, error = library_service.create_folder(
        db, payload.get("name") or "", parent_id
    )
    if error is not None:
        return JSONResponse({"detail": error}, status_code=400)
    return JSONResponse(_folder_json(folder), status_code=201)


@router.post("/api/documents/folders/{folder_id}/rename")
def rename_folder(
    folder_id: int, payload: dict, db: Session = Depends(get_db),
    _mgr: User = Depends(get_manager_or_admin),
):
    folder = db.get(DocumentFolder, folder_id)
    if folder is None:
        raise HTTPException(status_code=404, detail="folder not found")
    error = library_service.rename_folder(db, folder, payload.get("name") or "")
    if error is not None:
        return JSONResponse({"detail": error}, status_code=400)
    return _folder_json(folder)


@router.post("/api/documents/folders/{folder_id}/delete")
def delete_folder(
    folder_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    """Delete a folder — admin only, and only when it is empty (the
    service refuses when files or subfolders remain)."""
    folder = db.get(DocumentFolder, folder_id)
    if folder is None:
        raise HTTPException(status_code=404, detail="folder not found")
    error = library_service.delete_folder(db, folder)
    if error is not None:
        return JSONResponse({"detail": error}, status_code=400)
    return {"deleted": folder_id}


@router.post("/api/documents/{doc_id}/move")
def move_document(doc_id: int, payload: dict, db: Session = Depends(get_db),
                  _mgr: User = Depends(get_manager_or_admin)):
    """Move one file into a folder; folder_id null moves it to root."""
    doc = db.get(Document, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="not found")
    folder_id = payload.get("folder_id")
    if folder_id is not None:
        try:
            folder_id = int(folder_id)
        except (TypeError, ValueError):
            return JSONResponse({"detail": "文件夹不对"}, status_code=400)
    error = library_service.move_document(db, doc, folder_id)
    if error is not None:
        return JSONResponse({"detail": error}, status_code=400)
    return _serialize(doc)


@router.post("/api/documents/move")
def move_documents(payload: dict, db: Session = Depends(get_db),
                   _mgr: User = Depends(get_manager_or_admin)):
    """Bulk move; folder_id null moves the files to root."""
    folder_id = payload.get("folder_id")
    if folder_id is not None:
        try:
            folder_id = int(folder_id)
        except (TypeError, ValueError):
            return JSONResponse({"detail": "文件夹不对"}, status_code=400)
    try:
        doc_ids = [int(x) for x in (payload.get("doc_ids") or [])]
    except (TypeError, ValueError):
        return JSONResponse({"detail": "文件列表不对"}, status_code=400)
    moved, error = library_service.move_documents(db, doc_ids, folder_id)
    if error is not None:
        return JSONResponse({"detail": error}, status_code=400)
    return {"moved": moved}


@router.post("/api/documents/{doc_id}/delete")
def delete_file(
    doc_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    doc = db.get(Document, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="not found")
    library_service.delete_document(db, doc)
    return {"deleted": doc_id}


@router.get("/mail/api/docs/file/{legacy_id}")
def legacy_redirect(legacy_id: str, db: Session = Depends(get_db)):
    """Compat for old crm-hooks links (/mail/api/docs/file/<legacy_id>).

    The old library has been unreachable since the 2026-11-28 cutover,
    so this is a courtesy for anyone holding an old link: look the old
    id up and 302 to the new download. Unknown ids get a 404.
    """
    doc = (
        db.query(Document)
        .filter(Document.legacy_id == legacy_id)
        .first()
    )
    if doc is None:
        raise HTTPException(status_code=404, detail="not found")
    return RedirectResponse(
        url=f"/api/documents/{doc.id}/download", status_code=302
    )
