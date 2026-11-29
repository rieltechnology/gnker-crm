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
from app.models.document import Document, DocumentCategory
from app.rendering import templates
from app.routers.common import page_ctx
from app.services import library as library_service
from app.services.auth import get_admin_user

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
        "size_bytes": doc.size_bytes or 0,
        "width": doc.width,
        "height": doc.height,
        "sha256": (doc.sha256 or "")[:12],
        # ISO string: JSONResponse renders with stdlib json, which
        # cannot encode a datetime (that was a 500 on upload).
        "uploaded_at": doc.uploaded_at.isoformat() if doc.uploaded_at else None,
        "preview_url": f"/documents/files/{doc.id}",
        "download_url": f"/api/documents/{doc.id}/download",
    }


@router.get("/documents")
def list_page(
    request: Request,
    category: str = "",
    q: str = "",
    note: str = "",
    db: Session = Depends(get_db),
):
    docs = library_service.list_documents(db, category, q, note).all()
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
            categories=[c.value for c in DocumentCategory],
            category_labels=_CATEGORY_LABELS,
            note_groups=library_service.note_groups(db, category),
            documents=docs,
            total=len(docs),
            is_admin=getattr(request.state, "user", None) is not None
            and request.state.user.is_admin,
        ),
    )


@router.get("/api/documents")
def api_list(
    category: str = "",
    q: str = "",
    note: str = "",
    db: Session = Depends(get_db),
):
    docs = library_service.list_documents(db, category, q, note).all()
    return {"documents": [_serialize(d) for d in docs], "total": len(docs)}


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
    return FileResponse(
        path,
        media_type=library_service.media_type_for(doc.filename),
        filename=doc.name,
        content_disposition_type="inline",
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
    db: Session = Depends(get_db),
):
    data = await file.read()
    doc, error = library_service.store_upload(
        db, data, file.filename or "file", category, note
    )
    if error is not None:
        return JSONResponse({"detail": error}, status_code=400)
    return JSONResponse(_serialize(doc), status_code=201)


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
