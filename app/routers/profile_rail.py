"""Profile-rail actions: inline tags + quick next-action tasks.

Used by the shared _profile_rail.html partial in the WhatsApp / mail /
Messenger consoles. Every form carries a local ``next`` path so the
operator lands back on the same conversation after saving.
"""

from fastapi import APIRouter, Depends, Form
from fastapi.responses import RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Person, Task
from app.models.tag import CustomerTag
from app.routers.common import parse_date, parse_int

router = APIRouter(tags=["profile-rail"])


def _safe_next(next_path: str) -> str:
    path = (next_path or "").strip()
    if path.startswith("/") and not path.startswith("//"):
        return path
    return "/"


@router.post("/profile-rail/tags")
def add_tag(
    name: str = Form(...),
    company_id: str = Form(""),
    person_id: str = Form(""),
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    label = name.strip()[:50]
    cid = parse_int(company_id)
    pid = parse_int(person_id)
    # Tags attach to the company when there is one, else the person.
    if label and cid and db.get(Company, cid):
        exists = (
            db.query(CustomerTag)
            .filter(
                CustomerTag.company_id == cid,
                func.lower(CustomerTag.name) == label.lower(),
            )
            .first()
        )
        if not exists:
            db.add(CustomerTag(company_id=cid, name=label))
            db.commit()
    elif label and pid and db.get(Person, pid):
        exists = (
            db.query(CustomerTag)
            .filter(
                CustomerTag.person_id == pid,
                func.lower(CustomerTag.name) == label.lower(),
            )
            .first()
        )
        if not exists:
            db.add(CustomerTag(person_id=pid, name=label))
            db.commit()
    return RedirectResponse(url=_safe_next(next), status_code=303)


@router.post("/profile-rail/tags/{tag_id}/delete")
def delete_tag(
    tag_id: int,
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    tag = db.get(CustomerTag, tag_id)
    if tag is not None:
        db.delete(tag)
        db.commit()
    return RedirectResponse(url=_safe_next(next), status_code=303)


@router.post("/profile-rail/tasks")
def add_task(
    title: str = Form(...),
    due_date: str = Form(""),
    company_id: str = Form(""),
    person_id: str = Form(""),
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    label = title.strip()
    cid = parse_int(company_id)
    pid = parse_int(person_id)
    if label and (cid or pid):
        if cid and db.get(Company, cid):
            related_type, related_id = "company", cid
        elif pid and db.get(Person, pid):
            related_type, related_id = "person", pid
        else:
            related_type, related_id = "", None
        if related_id:
            db.add(
                Task(
                    title=label[:255],
                    due_date=parse_date(due_date),
                    related_type=related_type,
                    related_id=related_id,
                )
            )
            db.commit()
    return RedirectResponse(url=_safe_next(next), status_code=303)


@router.post("/profile-rail/opt-out")
def toggle_opt_out(
    channel: str = Form(""),
    opted_out: str = Form("1"),
    company_id: str = Form(""),
    person_id: str = Form(""),
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    """Manual opt-in/out toggle from the profile rail (batch C)."""
    from app.services.opt_out import CHANNELS, set_opt_out

    if channel in CHANNELS:
        person = db.get(Person, parse_int(person_id)) if parse_int(person_id) else None
        company = (
            db.get(Company, parse_int(company_id))
            if parse_int(company_id) else None
        )
        if person is not None or company is not None:
            set_opt_out(
                db, channel, opted_out == "1",
                person=person, company=company, source="manual",
            )
    return RedirectResponse(url=_safe_next(next), status_code=303)
