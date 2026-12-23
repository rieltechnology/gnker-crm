"""Tasks — follow-up list, create, edit, complete (pages + JSON API).

A task can be linked to an opportunity or a company through related_type /
related_id. Overdue means: still open and due_date is before today.
"""

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Opportunity, Task, User
from app.services.auth import get_current_user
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
        "owner_user_id": t.owner_user_id,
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


def _staff(db):
    return (db.query(User).filter(User.is_active == True)  # noqa: E712
            .order_by(User.id).all())


def _resolve_owner(db, owner_user_id_raw, fallback_id):
    """(owner_user_id, owner_text) from a submitted staff id.

    Blank/invalid staff id falls back to fallback_id (creator on
    create, current owner on edit when field absent is handled by
    caller). Owner text mirrors the staff display name for legacy
    displays that still read Task.owner.
    """
    uid = parse_int(owner_user_id_raw)
    if uid:
        user = db.get(User, uid)
        if user is not None and user.is_active:
            return user.id, (user.display_name or user.email)
    if fallback_id:
        user = db.get(User, fallback_id)
        if user is not None:
            return user.id, (user.display_name or user.email)
    return None, ""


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
            staff=_staff(db),
            current_user_id=getattr(request.state, "user", None).id
            if getattr(request.state, "user", None) else "",
        ),
    )


@router.post("/tasks/new")
def create_page(
    title: str = Form(...),
    due_date: str = Form(""),
    related_type: str = Form(""),
    related_id: str = Form(""),
    owner: str = Form(""),
    owner_user_id: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    uid, owner_text = _resolve_owner(db, owner_user_id, current_user.id)
    task = Task(
        title=title.strip(),
        due_date=parse_date(due_date),
        related_type=related_type.strip(),
        related_id=parse_int(related_id),
        owner=owner_text or owner.strip(),
        owner_user_id=uid,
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
            staff=_staff(db),
            current_user_id=getattr(request.state, "user", None).id
            if getattr(request.state, "user", None) else "",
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
    owner_user_id: str | None = Form(None),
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
    if owner_user_id is not None:
        if owner_user_id.strip() == "":
            task.owner_user_id = None
            task.owner = owner.strip()
        else:
            uid, owner_text = _resolve_owner(db, owner_user_id, task.owner_user_id)
            task.owner_user_id = uid
            task.owner = owner_text or owner.strip()
    elif owner.strip():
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
def api_create(payload: dict, db: Session = Depends(get_db),
               current_user=Depends(get_current_user)):
    if not (payload.get("title") or "").strip():
        raise HTTPException(status_code=400, detail="title is required")
    uid, owner_text = _resolve_owner(
        db, payload.get("owner_user_id"), current_user.id)
    task = Task(
        title=payload["title"].strip(),
        due_date=parse_date(payload.get("due_date")),
        related_type=(payload.get("related_type") or "").strip(),
        related_id=parse_int(payload.get("related_id")),
        owner=owner_text or (payload.get("owner") or "").strip(),
        owner_user_id=uid,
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
    if "owner_user_id" in payload:
        if payload.get("owner_user_id") in (None, ""):
            task.owner_user_id = None
        else:
            uid, owner_text = _resolve_owner(
                db, payload.get("owner_user_id"), task.owner_user_id)
            task.owner_user_id = uid
            if owner_text:
                task.owner = owner_text
    if "owner" in payload and "owner_user_id" not in payload:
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
