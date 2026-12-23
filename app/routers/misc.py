"""Plugin hub (phase 4) — serves our collector extension as a zip and
explains how to install it and the official 1688 plugin.

The document library used to be a placeholder here; it is now real
(app/routers/library.py, /documents), so this module only keeps the
plugin pages.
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


@router.get("/plugins")
def plugins_page(request: Request):
    """Old entry -> 货源中心采集插件 tab."""
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/sourcing-center?tab=plugin", status_code=303)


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
