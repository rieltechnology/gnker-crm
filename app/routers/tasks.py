"""Tasks — follow-up list, create, edit, complete (pages + JSON API).

A task can be linked to an opportunity or a company through related_type /
related_id. Overdue means: still open and due_date is before today.
"""

import re
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Opportunity, Person, Task, User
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
        "priority": t.priority or "normal",
        "completed_at": (
            t.completed_at.isoformat() if t.completed_at else None),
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

PRIORITIES = ("high", "normal", "low")
PRIORITY_LABELS = {"high": "高", "normal": "中", "low": "低"}


def parse_natural_due(text: str, today: date | None = None):
    """Quick-add date words -> (clean_title, due_date|None, priority).

    Supports 今天/明天/后天/下周一..日/本周X/X天后/MM-DD/YYYY-MM-DD and
    priority marks 高优先/紧急/低优先. Unknown text stays in the title.
    """
    today = today or date.today()
    title = (text or "").strip()
    priority = "normal"
    for word, prio in (("高优先", "high"), ("紧急", "high"),
                       ("低优先", "low")):
        if word in title:
            priority = prio
            title = title.replace(word, " ").strip()
            break
    due = None
    m = re.search(r"(\d{1,3})\s*天后", title)
    if m:
        due = today + timedelta(days=int(m.group(1)))
        title = (title[:m.start()] + title[m.end():]).strip()
    if due is None:
        for word, delta in (("后天", 2), ("明天", 1), ("今天", 0)):
            if word in title:
                due = today + timedelta(days=delta)
                title = title.replace(word, " ").strip()
                break
    if due is None:
        m = re.search(r"(下周|本周|这周)([一二三四五六日天])", title)
        if m:
            target = "一二三四五六日".index(
                "日" if m.group(2) == "天" else m.group(2))
            delta = (target - today.weekday()) % 7
            if m.group(1) == "下周":
                delta += 7 if delta == 0 else (7 - 0) * 0 + (
                    7 if target <= today.weekday() else 0)
                # 下周X = the X of next week.
                monday = today - timedelta(days=today.weekday()) + timedelta(7)
                due = monday + timedelta(days=target)
            else:
                due = today + timedelta(days=delta)
            title = (title[:m.start()] + title[m.end():]).strip()
    if due is None:
        m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", title)
        if m:
            try:
                due = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                title = (title[:m.start()] + title[m.end():]).strip()
            except ValueError:
                pass
    if due is None:
        m = re.search(r"(?<!\d)(\d{1,2})[-/](\d{1,2})(?!\d)", title)
        if m:
            try:
                due = date(today.year, int(m.group(1)), int(m.group(2)))
                if due < today:
                    due = date(today.year + 1, due.month, due.day)
                title = (title[:m.start()] + title[m.end():]).strip()
            except ValueError:
                pass
    title = re.sub(r"\s+", " ", title).strip(" ，,、")
    return title, due, priority


def _related_link(db: Session, t: Task):
    if t.related_type == "opportunity" and t.related_id:
        opp = db.get(Opportunity, t.related_id)
        if opp:
            return (f"商机：{opp.title}", f"/opportunities/{opp.id}")
        return ("商机（已删除）", "")
    if t.related_type == "company" and t.related_id:
        company = db.get(Company, t.related_id)
        if company:
            return (f"公司：{company.name}", f"/companies/{company.id}")
        return ("公司（已删除）", "")
    return ("", "")


@router.get("/tasks")
def list_page(
    request: Request,
    status: str | None = None,
    related_type: str | None = None,
    scope: str = "mine",
    db: Session = Depends(get_db),
):
    user = getattr(request.state, "user", None)
    can_team = bool(user and user.is_manager_or_admin)
    if scope != "team" or not can_team:
        scope = "mine"
    query = _apply_filters(db, status, related_type)
    if scope == "mine" and user is not None and not user.is_manager_or_admin:
        pass  # ownership loader already scopes sales to own + pool
    elif scope == "mine" and user is not None:
        query = query.filter(
            (Task.owner_user_id == user.id) | Task.owner_user_id.is_(None))
    pagination = paginate_query(query, request)
    tasks = pagination.items
    today = date.today()
    week_end = today + timedelta(days=6 - today.weekday())

    def group_of(t):
        if t.status == TaskStatus.DONE:
            return "done"
        if t.due_date is None:
            return "later"
        if t.due_date < today:
            return "overdue"
        if t.due_date == today:
            return "today"
        if t.due_date <= week_end:
            return "week"
        return "later"

    groups = []
    for key, label in (("overdue", "逾期"), ("today", "今天"),
                       ("week", "本周"), ("later", "以后 / 无日期"),
                       ("done", "已完成")):
        items = [t for t in tasks if group_of(t) == key]
        if items:
            groups.append({"key": key, "label": label, "tasks": items})

    # Completion stats over the same scope (not just this page).
    stat_q = db.query(Task)
    if scope == "mine" and user is not None and user.is_manager_or_admin:
        stat_q = stat_q.filter(
            (Task.owner_user_id == user.id) | Task.owner_user_id.is_(None))
    all_tasks = stat_q.all()
    done_n = sum(1 for t in all_tasks if t.status == TaskStatus.DONE)
    open_n = len(all_tasks) - done_n
    week_start = today - timedelta(days=today.weekday())
    done_week = sum(
        1 for t in all_tasks
        if t.completed_at and t.completed_at.date() >= week_start)
    stats = {
        "open": open_n, "done": done_n, "done_week": done_week,
        "overdue": sum(1 for t in all_tasks
                       if t.status == TaskStatus.OPEN
                       and t.due_date and t.due_date < today),
        "rate": round(done_n * 100 / len(all_tasks)) if all_tasks else 0,
    }
    links = {t.id: _related_link(db, t) for t in tasks}
    return templates.TemplateResponse(
        request,
        "tasks/list.html",
        page_ctx(
            request,
            "tasks",
            tasks=tasks,
            groups=groups,
            stats=stats,
            scope=scope,
            can_team=can_team,
            pagination=pagination,
            status=status or "",
            related_type=related_type or "",
            labels={tid: v[0] for tid, v in links.items()},
            links={tid: v[1] for tid, v in links.items()},
            overdue_ids={
                t.id for t in tasks
                if t.status == TaskStatus.OPEN
                and t.due_date is not None and t.due_date < today
            },
            priority_labels=PRIORITY_LABELS,
            today=today,
        ),
    )


@router.post("/tasks/quick")
def quick_add(
    text: str = Form(...),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Quick create: '明天跟进 K400 报价 高优先' -> title/due/priority."""
    title, due, priority = parse_natural_due(text)
    if title:
        uid, owner_text = _resolve_owner(db, "", current_user.id)
        db.add(Task(title=title, due_date=due, priority=priority,
                    owner=owner_text, owner_user_id=uid))
        db.commit()
    return RedirectResponse(url="/tasks", status_code=303)


@router.post("/tasks/{task_id}/postpone")
def postpone_page(task_id: int, days: str = Form("1"),
                  db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if task is not None and task.status == TaskStatus.OPEN:
        n = parse_int(days) or 1
        base = task.due_date or date.today()
        task.due_date = max(base, date.today()) + timedelta(days=n)
        db.commit()
    return RedirectResponse(url="/tasks", status_code=303)


@router.get("/tasks/new")
def new_page(
    request: Request,
    related_type: str | None = None,
    related_id: int | None = None,
    title: str = "",
    notes: str = "",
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
            people=db.query(Person).order_by(Person.name.asc()).all(),
            preselect_type=related_type or "",
            preselect_id=related_id or "",
            prefill_title=title.strip()[:255],
            prefill_notes=notes.strip()[:1000],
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
    priority: str = Form("normal"),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    uid, owner_text = _resolve_owner(db, owner_user_id, current_user.id)
    task = Task(
        priority=priority if priority in PRIORITIES else "normal",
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
            people=db.query(Person).order_by(Person.name.asc()).all(),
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
    priority: str = Form("normal"),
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
    task.priority = priority if priority in PRIORITIES else "normal"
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
        task.completed_at = (
            datetime.utcnow() if task.status == TaskStatus.DONE else None)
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
