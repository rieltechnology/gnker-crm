"""People (contacts) — list, create, edit, delete (pages + JSON API)."""

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.services.auth import get_admin_user, get_current_user
from app.services.permissions import log_audit
from app.models import Company, Opportunity, Person
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query, parse_int

router = APIRouter(tags=["people"])


def _serialize(p: Person) -> dict:
    return {
        "id": p.id,
        "company_id": p.company_id,
        "name": p.name,
        "email": p.email,
        "phone": p.phone,
        "title": p.title,
        "owner_user_id": p.owner_user_id,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def _apply_filters(db: Session, q: str | None, company_id: int | None):
    query = db.query(Person)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Person.name.ilike(like))
            | (Person.email.ilike(like))
            | (Person.title.ilike(like))
            | (Person.phone.ilike(like))
        )
    if company_id:
        query = query.filter(Person.company_id == company_id)
    return query.order_by(Person.name.asc())


import re as _re

_EMAIL_RE = _re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _email_error(email: str) -> str:
    email = (email or "").strip()
    if email and not _EMAIL_RE.match(email):
        return "邮箱格式不正确，请检查后再保存"
    return ""


def _duplicate_email_warnings(db, email, exclude_id=None):
    email = (email or "").strip().lower()
    if not email:
        return []
    rows = (
        db.query(Person)
        .filter(Person.email.ilike(email), Person.deleted_at.is_(None))
        .all()
    )
    return [
        f"邮箱 {email} 已存在于联系人「{p.name}」（#{p.id}）"
        for p in rows if not exclude_id or p.id != exclude_id
    ]


def _form_error(request, db, *, person, company_id, values, error="", warning=""):
    companies = db.query(Company).order_by(Company.name.asc()).all()
    return templates.TemplateResponse(
        request, "people/form.html",
        page_ctx(request, "people", person=person, companies=companies,
                 preselect_company=company_id, error=error,
                 warning=warning, values=values),
        status_code=400,
    )


# ---- Pages ----

@router.get("/people")
def list_page(
    request: Request,
    q: str | None = None,
    company_id: int | None = None,
    db: Session = Depends(get_db),
):
    pagination = paginate_query(_apply_filters(db, q, company_id), request)
    people = pagination.items
    companies = db.query(Company).order_by(Company.name.asc()).all()
    company_map = {c.id: c.name for c in companies}
    return templates.TemplateResponse(
        request,
        "people/list.html",
        page_ctx(
            request,
            "people",
            people=people,
            pagination=pagination,
            companies=companies,
            company_map=company_map,
            q=q or "",
            company_id=company_id or "",
        ),
    )


@router.get("/people/{person_id:int}")
def detail_page(
    request: Request, person_id: int, tl_page: int = 1,
    db: Session = Depends(get_db),
):
    """Contact detail (batch4): identity, company, deals, quotes /
    samples, cross-channel timeline, tasks, tags — every section
    links onward instead of dead-ending at the edit form."""
    from sqlalchemy import or_

    from app.models import Quote, Sample, Task
    from app.models.tag import CustomerTag
    from app.services.timeline import person_timeline

    person = db.get(Person, person_id)
    if person is None or person.deleted_at:
        return RedirectResponse(url="/people", status_code=303)
    company = db.get(Company, person.company_id)
    opps = (
        db.query(Opportunity)
        .filter(or_(Opportunity.person_id == person.id,
                    Opportunity.company_id == person.company_id),
                Opportunity.deleted_at.is_(None))
        .order_by(Opportunity.updated_at.desc(), Opportunity.id.desc())
        .all()
    )
    opp_ids = [o.id for o in opps]
    quotes = (
        db.query(Quote).filter(Quote.opportunity_id.in_(opp_ids))
        .order_by(Quote.created_at.desc(), Quote.id.desc()).limit(20).all()
        if opp_ids else []
    )
    samples = (
        db.query(Sample).filter(Sample.opportunity_id.in_(opp_ids))
        .order_by(Sample.created_at.desc(), Sample.id.desc()).limit(20).all()
        if opp_ids else []
    )
    task_conds = [
        (Task.related_type == "person") & (Task.related_id == person.id),
        (Task.related_type == "company")
        & (Task.related_id == person.company_id),
    ]
    if opp_ids:
        task_conds.append(
            (Task.related_type == "opportunity")
            & Task.related_id.in_(opp_ids))
    tasks = (
        db.query(Task).filter(or_(*task_conds))
        .order_by(Task.id.desc()).limit(20).all()
    )
    tags = (
        db.query(CustomerTag)
        .filter(or_(CustomerTag.person_id == person.id,
                    CustomerTag.company_id == person.company_id))
        .order_by(CustomerTag.id.asc()).all()
    )
    latest_open = next(
        (o for o in opps if o.stage.value not in ("成交", "丢单")), None)
    return templates.TemplateResponse(
        request,
        "people/detail.html",
        page_ctx(
            request, "people", person=person, company=company,
            opportunities=opps, quotes=quotes, samples=samples,
            tasks=tasks, tags=tags, latest_open_opp=latest_open,
            timeline=person_timeline(db, person, page=tl_page),
        ),
    )


@router.get("/people/new")
def new_page(request: Request, company_id: int | None = None, db: Session = Depends(get_db)):
    companies = db.query(Company).order_by(Company.name.asc()).all()
    return templates.TemplateResponse(
        request,
        "people/form.html",
        page_ctx(
            request, "people", person=None, companies=companies,
            preselect_company=company_id or "",
            error="", warning="", values=None,
        ),
    )


@router.post("/people/new")
def create_page(
    request: Request,
    company_id: int = Form(...),
    name: str = Form(...),
    email: str = Form(""),
    phone: str = Form(""),
    title: str = Form(""),
    confirm_duplicate: str = Form(""),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    values = {"name": name, "email": email, "phone": phone, "title": title}
    err = _email_error(email)
    if err:
        return _form_error(request, db, person=None, company_id=company_id,
                           values=values, error=err)
    warnings = _duplicate_email_warnings(db, email)
    if warnings and confirm_duplicate not in ("1", "on", "true", "yes"):
        return _form_error(
            request, db, person=None, company_id=company_id, values=values,
            warning="；".join(warnings) + "。如确认仍要新建，勾选下方确认后保存。")
    person = Person(
        company_id=company_id,
        name=name.strip(),
        email=email.strip(),
        phone=phone.strip(),
        title=title.strip(),
        owner_user_id=current_user.id,
    )
    db.add(person)
    db.commit()
    return RedirectResponse(url=f"/companies/{company_id}", status_code=303)


@router.get("/people/{person_id}/edit")
def edit_page(request: Request, person_id: int, db: Session = Depends(get_db)):
    person = db.get(Person, person_id)
    if person is None:
        return RedirectResponse(url="/people", status_code=303)
    companies = db.query(Company).order_by(Company.name.asc()).all()
    return templates.TemplateResponse(
        request,
        "people/form.html",
        page_ctx(
            request, "people", person=person, companies=companies,
            preselect_company=person.company_id,
            error="", warning="", values=None,
        ),
    )


@router.post("/people/{person_id}/edit")
def update_page(
    request: Request,
    person_id: int,
    company_id: int = Form(...),
    name: str = Form(...),
    email: str = Form(""),
    phone: str = Form(""),
    title: str = Form(""),
    confirm_duplicate: str = Form(""),
    db: Session = Depends(get_db),
):
    person = db.get(Person, person_id)
    if person is None:
        return RedirectResponse(url="/people", status_code=303)
    values = {"name": name, "email": email, "phone": phone, "title": title}
    err = _email_error(email)
    if err:
        return _form_error(request, db, person=person, company_id=company_id,
                           values=values, error=err)
    warnings = _duplicate_email_warnings(db, email, exclude_id=person_id)
    if warnings and confirm_duplicate not in ("1", "on", "true", "yes"):
        return _form_error(
            request, db, person=person, company_id=company_id, values=values,
            warning="；".join(warnings) + "。如确认仍要保存，勾选下方确认后保存。")
    person.company_id = company_id
    person.name = name.strip()
    person.email = email.strip()
    person.phone = phone.strip()
    person.title = title.strip()
    db.commit()
    return RedirectResponse(url=f"/companies/{company_id}", status_code=303)


@router.post("/people/{person_id}/delete")
def delete_page(person_id: int, db: Session = Depends(get_db), admin=Depends(get_admin_user)):
    person = db.get(Person, person_id)
    if person is not None:
        # Opportunities pointing at this person keep working without a contact.
        db.query(Opportunity).filter(Opportunity.person_id == person_id).update(
            {Opportunity.person_id: None}
        )
        company_id = person.company_id
        log_audit(db, admin, "delete", "person", person.id, person.name)
        db.delete(person)
        db.commit()
        return RedirectResponse(url=f"/companies/{company_id}", status_code=303)
    return RedirectResponse(url="/people", status_code=303)


# ---- JSON API ----

@router.get("/api/people")
def api_list(
    q: str | None = None,
    company_id: int | None = None,
    db: Session = Depends(get_db),
):
    return [_serialize(p) for p in _apply_filters(db, q, company_id).all()]


@router.get("/api/people/{person_id}")
def api_get(person_id: int, db: Session = Depends(get_db)):
    person = db.get(Person, person_id)
    if person is None:
        raise HTTPException(status_code=404, detail="not found")
    return _serialize(person)


@router.post("/api/people", status_code=201)
def api_create(payload: dict, db: Session = Depends(get_db),
               current_user=Depends(get_current_user)):
    if not (payload.get("name") or "").strip():
        raise HTTPException(status_code=400, detail="name is required")
    if not parse_int(payload.get("company_id")):
        raise HTTPException(status_code=400, detail="company_id is required")
    err = _email_error(payload.get("email") or "")
    if err:
        raise HTTPException(status_code=400, detail=err)
    warnings = _duplicate_email_warnings(db, payload.get("email") or "")
    person = Person(
        company_id=int(payload["company_id"]),
        name=payload["name"].strip(),
        email=(payload.get("email") or "").strip(),
        phone=(payload.get("phone") or "").strip(),
        title=(payload.get("title") or "").strip(),
        owner_user_id=current_user.id,
    )
    db.add(person)
    db.commit()
    db.refresh(person)
    out = _serialize(person)
    out["warnings"] = warnings
    return out


@router.put("/api/people/{person_id}")
def api_update(person_id: int, payload: dict, db: Session = Depends(get_db)):
    person = db.get(Person, person_id)
    if person is None:
        raise HTTPException(status_code=404, detail="not found")
    if "company_id" in payload and parse_int(payload.get("company_id")):
        person.company_id = int(payload["company_id"])
    if "email" in payload:
        err = _email_error(payload.get("email") or "")
        if err:
            raise HTTPException(status_code=400, detail=err)
    for field in ("name", "email", "phone", "title"):
        if field in payload:
            setattr(person, field, (payload[field] or "").strip())
    db.commit()
    out = _serialize(person)
    out["warnings"] = _duplicate_email_warnings(
        db, person.email, exclude_id=person.id)
    return out


@router.delete("/api/people/{person_id}")
def api_delete(person_id: int, db: Session = Depends(get_db), admin=Depends(get_admin_user)):
    person = db.get(Person, person_id)
    if person is None:
        raise HTTPException(status_code=404, detail="not found")
    db.query(Opportunity).filter(Opportunity.person_id == person_id).update(
        {Opportunity.person_id: None}
    )
    db.delete(person)
    db.commit()
    return {"deleted": person_id}
