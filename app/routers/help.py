"""User manual — how to run the GNKER sales workbench day to day."""

from fastapi import APIRouter, Request

from app.rendering import templates
from app.routers.common import page_ctx

router = APIRouter(tags=["help"])


@router.get("/help")
def help_page(request: Request):
    return templates.TemplateResponse(
        request,
        "help.html",
        page_ctx(request, "help"),
    )
