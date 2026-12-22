"""Workbench extreme pack pages: 今日行动中心 / 客户评分与标签 /
重复客户检测 / 经营洞察. See app/services/workbench.py."""

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company
from app.rendering import templates
from app.routers.common import page_ctx
from app.services import quote_requests as qr_service
from app.services import web_chat as web_chat_service
from app.services import insights_today, whatsapp_stats, workbench

router = APIRouter(tags=["workbench"])


@router.get("/today")
def today_page(request: Request, db: Session = Depends(get_db), msg: str = ""):
    return templates.TemplateResponse(
        request,
        "workbench/today.html",
        page_ctx(
            request, "today",
            overview=workbench.today_overview(db),
            whatsapp=whatsapp_stats.whatsapp_stats(db),
            quote_requests_pending=qr_service.pending_count(db),
            webchat_high_intent_pending=web_chat_service.high_intent_pending_count(db),
            insight=insights_today.today_insight(db),
            msg=msg,
        ),
    )


@router.post("/today/cadence")
def today_cadence(db: Session = Depends(get_db)):
    result = workbench.generate_cadence_tasks(db)
    return RedirectResponse(
        url=f"/today?msg=已生成 {result['created']} 条跟进任务",
        status_code=303,
    )


@router.get("/workbench/scores")
def scores_page(request: Request, db: Session = Depends(get_db), tag: str = ""):
    rows = workbench.ranked_companies(db, limit=200)
    if tag:
        rows = [r for r in rows if tag in r["tags"]]
    return templates.TemplateResponse(
        request,
        "workbench/scores.html",
        page_ctx(
            request, "scores", rows=rows, tag=tag,
            tag_cloud=workbench.tag_cloud(db),
        ),
    )


@router.post("/workbench/companies/{company_id}/tags")
def save_tags(
    company_id: int,
    tags: str = Form(""),
    db: Session = Depends(get_db),
):
    company = db.get(Company, company_id)
    if company is None:
        return RedirectResponse(url="/workbench/scores", status_code=303)
    workbench.set_company_tags(
        db, company_id, [t for t in tags.replace("，", ",").split(",")]
    )
    return RedirectResponse(url="/workbench/scores", status_code=303)


@router.get("/workbench/duplicates")
def duplicates_page(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        request,
        "workbench/duplicates.html",
        page_ctx(request, "duplicates", dup=workbench.find_duplicates(db)),
    )


@router.get("/workbench/insights")
def insights_page(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        request,
        "workbench/insights.html",
        page_ctx(request, "insights", data=workbench.insights(db)),
    )
