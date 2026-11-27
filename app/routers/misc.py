"""Placeholder pages for modules that land in later phases.

The document library (phase 4) is not built yet; its nav entry points
here so the sidebar never links to a dead end. The page says plainly
what is coming instead of faking the feature.
"""

from fastapi import APIRouter, Request

from app.rendering import templates
from app.routers.common import page_ctx

router = APIRouter(tags=["later"])


@router.get("/documents")
def documents_page(request: Request):
    return templates.TemplateResponse(
        request,
        "misc/placeholder.html",
        page_ctx(
            request,
            "documents",
            title="文档库",
            body="文档库在第四阶段做：文档、报价单、产品图片的集中上传、分类和下载。",
        ),
    )
