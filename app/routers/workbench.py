"""Workbench extreme pack pages: 今日行动中心 / 客户评分与标签 /
重复客户检测 / 经营洞察. See app/services/workbench.py."""

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Task
from app.models.task import TaskStatus
from app.rendering import templates
from app.routers.common import page_ctx, paginate_list
from app.services import quote_requests as qr_service
from app.services import web_chat as web_chat_service
from app.services import insights_today, whatsapp_qr_outreach, whatsapp_stats, workbench
from app.services.auth import get_current_user, get_manager_or_admin
from app.services.permissions import owner_visible

router = APIRouter(tags=["workbench"])


def _funnel_today(db):
    from app.services import funnel

    funnel.refresh_lead_temperatures(db)
    sla_all = funnel.sla_overdue(db)
    return {
        "hot_leads": funnel.hot_leads(db),
        "sla": sla_all[:10],
        "sla_total": len(sla_all),
        "weighted": funnel.weighted_pipeline(db),
        "temp_labels": funnel.TEMP_LABELS,
    }


@router.get("/today")
def today_page(request: Request, db: Session = Depends(get_db), msg: str = ""):
    # whatsapp_stats is the expensive aggregate; compute it once and
    # share it with the insight card instead of computing twice.
    stats = whatsapp_stats.whatsapp_stats(db)
    return templates.TemplateResponse(
        request,
        "workbench/today.html",
        page_ctx(
            request, "today",
            overview=workbench.today_overview(db),
            whatsapp=stats,
            quote_requests_pending=qr_service.pending_count(db),
            webchat_high_intent_pending=web_chat_service.high_intent_pending_count(db),
            insight=insights_today.today_insight(db, whatsapp=stats),
            funnel_today=_funnel_today(db),
            waqr_high_intent=whatsapp_qr_outreach.high_intent_recent(db),
            msg=msg,
        ),
    )


@router.post("/today/cadence")
def today_cadence(db: Session = Depends(get_db),
                  user=Depends(get_manager_or_admin)):
    result = workbench.generate_cadence_tasks(db, owner_user_id=user.id)
    return RedirectResponse(
        url=f"/today?msg=已生成 {result['created']} 条跟进任务",
        status_code=303,
    )


@router.post("/today/tasks/{task_id}/complete")
def today_task_complete(task_id: int, db: Session = Depends(get_db),
                        user=Depends(get_current_user)):
    task = db.get(Task, task_id)
    if task is None or not owner_visible(task, user):
        return PlainTextResponse("任务不存在或无权查看", status_code=404)
    task.status = TaskStatus.DONE
    db.add(task)
    db.commit()
    return RedirectResponse(url="/today?msg=任务已完成", status_code=303)


@router.get("/workbench/scores")
def scores_page(request: Request, db: Session = Depends(get_db), tag: str = ""):
    rows = workbench.ranked_companies(db, limit=200)
    if tag:
        rows = [r for r in rows if tag in r["tags"]]
    pagination = paginate_list(rows, request)
    rows = pagination.items
    return templates.TemplateResponse(
        request,
        "workbench/scores.html",
        page_ctx(
            request, "scores", rows=rows, tag=tag, pagination=pagination,
            tag_cloud=workbench.tag_cloud(db),
        ),
    )


@router.post("/workbench/companies/{company_id}/tags")
def save_tags(
    company_id: int,
    tags: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    company = db.get(Company, company_id)
    if company is None or company.deleted_at or not owner_visible(company, user):
        return PlainTextResponse("公司不存在或无权查看", status_code=404)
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
