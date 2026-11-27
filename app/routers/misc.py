"""Placeholder pages for modules that land in later phases + plugin hub.

The document library (a later phase) is not built yet; its nav entry
points here so the sidebar never links to a dead end. The page says
plainly what is coming instead of faking the feature.

The plugin hub (/plugins, phase 4) is real: it serves our collector
extension as a zip and explains how to install it and the official 1688
plugin.
"""

import io
import zipfile
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import Response

from app.rendering import templates
from app.routers.common import page_ctx

router = APIRouter(tags=["later"])

EXTENSION_DIR = Path(__file__).resolve().parent.parent.parent / "extension"


@router.get("/documents")
def documents_page(request: Request):
    return templates.TemplateResponse(
        request,
        "misc/placeholder.html",
        page_ctx(
            request,
            "documents",
            title="文档库",
            body="文档库在后续阶段做：文档、报价单、产品图片的集中上传、分类和下载。",
        ),
    )


@router.get("/plugins")
def plugins_page(request: Request):
    return templates.TemplateResponse(
        request,
        "misc/plugins.html",
        page_ctx(request, "plugins"),
    )


@router.get("/plugins/download/gnker-collector.zip")
def download_extension():
    """Zip the extension/ source tree on the fly (text files only)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(EXTENSION_DIR.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(EXTENSION_DIR))
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="gnker-collector.zip"'
        },
    )
