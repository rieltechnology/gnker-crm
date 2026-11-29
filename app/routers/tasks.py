"""Tasks — follow-up list, create, edit, complete (pages + JSON API).

A task can be linked to an opportunity or a company through related_type /
related_id. Overdue means: still open and due_date is before today.
"""

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Opportunity, Task
from app.models.task import TaskStatus
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query, parse_date, parse_int

router = APIRouter(tags=["tasks"])


def _serialize(t: Task) -> dict:
    return {
        "id": t.id,
        "title": t.title,
        "status": t.status.value,
        "due_date": t.due_date.isoformat() if t.due_date else None,
        "related_type": t.related_type,
        "related_id": t.related_id,
        "owner": t.owner,
        "notes": t.notes,
        "overdue": bool(
            t.status == TaskStatus.OPEN
            and t.due_date is not None
            and t.due_date < date.today()
        ),
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


def _apply_filters(db: Session, status: str | None, related_type: str | None):
    query = db.query(Task)
    if status == "open":
        query = query.filter(Task.status == TaskStatus.OPEN)
    elif status == "done":
        query = query.filter(Task.status == TaskStatus.DONE)
    if related_type:
        query = query.filter(Task.related_type == related_type)
    return query.order_by(
        Task.status.asc(), Task.due_date.asc().nulls_last(), Task.id.desc()
    )


def _related_label(db: Session, t: Task) -> str:
    if t.related_type == "opportunity" and t.related_id:
        opp = db.get(Opportunity, t.related_id)
        return f"商机：{opp.title}" if opp else "商机（已删除）"
    if t.related_type == "company" and t.related_id:
        company = db.get(Company, t.related_id)
        return f"公司：{company.name}" if company else "公司（已删除）"
    return "—"


# ---- Pages ----

@router.get("/tasks")
def list_page(
    request: Request,
    status: str | None = None,
    related_type: str | None = None,
    db: Session = Depends(get_db),
):
    pagination = paginate_query(_apply_filters(db, status, related_type), request)
    tasks = pagination.items
    return templates.TemplateResponse(
        request,
        "tasks/list.html",
        page_ctx(
            request,
            "tasks",
            tasks=tasks,
            pagination=pagination,
            status=status or "",
            related_type=related_type or "",
            labels={t.id: _related_label(db, t) for t in tasks},
            overdue_ids={
                t.id
                for t in tasks
                if t.status == TaskStatus.OPEN
                and t.due_date is not None
                and t.due_date < date.today()
            },
            today=date.today(),
        ),
    )


@router.get("/tasks/new")
def new_page(
    request: Request,
    related_type: str | None = None,
    related_id: int | None = None,
    db: Session = Depends(get_db),
):
    opportunities = db.query(Opportunity).order_by(Opportunity.id.desc()).all()
    companies = db.query(Company).order_by(Company.name.asc()).all()
    return templates.TemplateResponse(
        request,
        "tasks/form.html",
        page_ctx(
            request,
            "tasks",
            task=None,
            opportunities=opportunities,
            companies=companies,
            preselect_type=related_type or "",
            preselect_id=related_id or "",
        ),
    )


@router.post("/tasks/new")
def create_page(
    title: str = Form(...),
    due_date: str = Form(""),
    related_type: str = Form(""),
    related_id: str = Form(""),
    owner: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    task = Task(
        title=title.strip(),
        due_date=parse_date(due_date),
        related_type=related_type.strip(),
        related_id=parse_int(related_id),
        owner=owner.strip(),
        notes=notes.strip(),
    )
    db.add(task)
    db.commit()
    return RedirectResponse(url="/tasks", status_code=303)


@router.get("/tasks/{task_id}/edit")
def edit_page(request: Request, task_id: int, db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if task is None:
        return RedirectResponse(url="/tasks", status_code=303)
    opportunities = db.query(Opportunity).order_by(Opportunity.id.desc()).all()
    companies = db.query(Company).order_by(Company.name.asc()).all()
    return templates.TemplateResponse(
        request,
        "tasks/form.html",
        page_ctx(
            request,
            "tasks",
            task=task,
            opportunities=opportunities,
            companies=companies,
            preselect_type=task.related_type,
            preselect_id=task.related_id or "",
        ),
    )


@router.post("/tasks/{task_id}/edit")
def update_page(
    task_id: int,
    title: str = Form(...),
    due_date: str = Form(""),
    related_type: str = Form(""),
    related_id: str = Form(""),
    owner: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    task = db.get(Task, task_id)
    if task is None:
        return RedirectResponse(url="/tasks", status_code=303)
    task.title = title.strip()
    task.due_date = parse_date(due_date)
    task.related_type = related_type.strip()
    task.related_id = parse_int(related_id)
    task.owner = owner.strip()
    task.notes = notes.strip()
    db.commit()
    return RedirectResponse(url="/tasks", status_code=303)


@router.post("/tasks/{task_id}/toggle")
def toggle_page(task_id: int, db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if task is not None:
        task.status = (
            TaskStatus.DONE if task.status == TaskStatus.OPEN else TaskStatus.OPEN
        )
        db.commit()
    return RedirectResponse(url="/tasks", status_code=303)


@router.post("/tasks/{task_id}/delete")
def delete_page(task_id: int, db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if task is not None:
        db.delete(task)
        db.commit()
    return RedirectResponse(url="/tasks", status_code=303)


# ---- JSON API ----

@router.get("/api/tasks")
def api_list(
    status: str | None = None,
    related_type: str | None = None,
    db: Session = Depends(get_db),
):
    return [_serialize(t) for t in _apply_filters(db, status, related_type).all()]


@router.get("/api/tasks/{task_id}")
def api_get(task_id: int, db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="not found")
    return _serialize(task)


@router.post("/api/tasks", status_code=201)
def api_create(payload: dict, db: Session = Depends(get_db)):
    if not (payload.get("title") or "").strip():
        raise HTTPException(status_code=400, detail="title is required")
    task = Task(
        title=payload["title"].strip(),
        due_date=parse_date(payload.get("due_date")),
        related_type=(payload.get("related_type") or "").strip(),
        related_id=parse_int(payload.get("related_id")),
        owner=(payload.get("owner") or "").strip(),
        notes=(payload.get("notes") or "").strip(),
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return _serialize(task)


@router.put("/api/tasks/{task_id}")
def api_update(task_id: int, payload: dict, db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="not found")
    if "title" in payload:
        task.title = (payload["title"] or "").strip()
    if "status" in payload:
        try:
            task.status = TaskStatus(payload["status"])
        except ValueError:
            pass
    if "due_date" in payload:
        task.due_date = parse_date(payload.get("due_date"))
    if "related_type" in payload:
        task.related_type = (payload["related_type"] or "").strip()
    if "related_id" in payload:
        task.related_id = parse_int(payload.get("related_id"))
    if "owner" in payload:
        task.owner = (payload["owner"] or "").strip()
    if "notes" in payload:
        task.notes = (payload["notes"] or "").strip()
    db.commit()
    return _serialize(task)


@router.delete("/api/tasks/{task_id}")
def api_delete(task_id: int, db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="not found")
    db.delete(task)
    db.commit()
    return {"deleted": task_id}
