"""Placeholder pages for modules that land in later phases.

Mail (phase 3) and the document library (phase 4) are not built yet; their
nav entries point here so the sidebar never links to a dead end. The page
says plainly what is coming instead of faking the feature.
"""

from fastapi import APIRouter, Request

from app.rendering import templates
from app.routers.common import page_ctx

router = APIRouter(tags=["later"])


@router.get("/mail")
def mail_page(request: Request):
    return templates.TemplateResponse(
        request,
        "misc/placeholder.html",
        page_ctx(
            request,
            "mail",
            title="邮件",
            body="邮件模块在第三阶段做：连接 Gmail / IMAP 账号、同步收件箱、发信、签名、报价直发。现在先用现有的邮箱处理邮件。",
        ),
    )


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
