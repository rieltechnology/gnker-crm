"""Workflows — automated follow-up rules (rebuilt from Twenty).

List, enable/disable and run-now live here; the scheduled execution
runs inside the existing worker loop (app/worker.py).
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User, Workflow, WorkflowRun
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query
from app.services import workflows as workflow_service
from app.services.auth import get_manager_or_admin

router = APIRouter(tags=["workflows"])


@router.get("/workflows")
def workflows_page(request: Request, db: Session = Depends(get_db)):
    workflows = workflow_service.ensure_workflows(db)
    # Each rule's latest run queried directly (the old newest-50 scan
    # silently lost rules whose last run was older than 50 runs).
    last_runs = {}
    for w in workflows:
        run = (
            db.query(WorkflowRun)
            .filter(WorkflowRun.workflow_id == w.id)
            .order_by(WorkflowRun.ran_at.desc(), WorkflowRun.id.desc())
            .first()
        )
        if run is not None:
            last_runs[w.id] = run
    pagination = paginate_query(
        db.query(WorkflowRun).order_by(
            WorkflowRun.ran_at.desc(), WorkflowRun.id.desc()),
        request,
    )
    recent = pagination.items
    by_id = {w.id: w for w in workflows}
    return templates.TemplateResponse(
        request,
        "workflows/list.html",
        page_ctx(
            request,
            "workflows",
            workflows=workflows,
            last_runs=last_runs,
            recent=recent,
            pagination=pagination,
            by_id=by_id,
        ),
    )


@router.post("/workflows/{key}/toggle")
def workflow_toggle(
    key: str, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    workflow = db.query(Workflow).filter(Workflow.key == key).first()
    if workflow is not None:
        workflow.enabled = not workflow.enabled
        db.commit()
    return RedirectResponse(url="/workflows", status_code=303)


@router.post("/workflows/{key}/run")
def workflow_run_now(
    key: str, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    workflow = db.query(Workflow).filter(Workflow.key == key).first()
    if workflow is not None and workflow.enabled:
        workflow_service.run_workflow(db, workflow)
    return RedirectResponse(url="/workflows", status_code=303)
