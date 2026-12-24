"""Companies — list, detail, create, edit, delete (pages + JSON API)."""

from datetime import datetime

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Message, Note, Opportunity, Person, Quote, Sample, Task
from app.models.note import NoteType
from app.models.task import TaskStatus
from app.rendering import templates
from app.routers.common import page_ctx, paginate_list, paginate_query, parse_int
from app.services.auth import get_admin_user, get_current_user
from app.services.permissions import log_audit

router = APIRouter(tags=["companies"])


def _serialize(c: Company) -> dict:
    return {
        "id": c.id,
        "name": c.name,
        "website": c.website,
        "country": c.country,
        "type": c.type,
        "source": c.source,
        "notes": c.notes,
        "owner_user_id": c.owner_user_id,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


def _apply_filters(db: Session, q: str | None, type_: str | None, country: str | None):
    query = db.query(Company)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Company.name.ilike(like)) | (Company.website.ilike(like))
        )
    if type_:
        query = query.filter(Company.type == type_)
    if country:
        query = query.filter(Company.country == country)
    return query.order_by(Company.name.asc())


# ---- Pages ----

@router.get("/companies")
def list_page(
    request: Request,
    q: str | None = None,
    type: str | None = None,
    country: str | None = None,
    segment: int | None = None,
    db: Session = Depends(get_db),
):
    from app.models.engagement import Segment
    from app.services import segments as segments_service

    segment_rows = db.query(Segment).order_by(Segment.id.desc()).all()
    active_segment = db.get(Segment, segment) if segment else None
    if active_segment is not None:
        resolved = segments_service.resolve_companies(
            db, segments_service.segment_filters(active_segment)
        )
        if q:
            resolved = [c for c in resolved if q.lower() in c.name.lower()]
        pagination = paginate_list(resolved, request)
        companies = pagination.items
    else:
        companies = _apply_filters(db, q, type, country)
        pagination = paginate_query(companies, request)
        companies = pagination.items
    types = sorted({c.type for c in db.query(Company).all() if c.type})
    countries = sorted({c.country for c in db.query(Company).all() if c.country})
    return templates.TemplateResponse(
        request,
        "companies/list.html",
        page_ctx(
            request,
            "companies",
            companies=companies,
            pagination=pagination,
            q=q or "",
            type=type or "",
            country=country or "",
            types=types,
            countries=countries,
            segments=segment_rows,
            active_segment=active_segment,
        ),
    )


def _duplicate_warnings(db, name, website, exclude_id=None):
    """Same-name / same-domain warnings for manual company creation."""
    warnings = []
    name = (name or "").strip()
    domain = _company_domain(website or "")
    rows = db.query(Company).filter(Company.deleted_at.is_(None)).all()
    for c in rows:
        if exclude_id and c.id == exclude_id:
            continue
        if name and c.name.strip().lower() == name.lower():
            warnings.append(f"已存在同名公司「{c.name}」（#{c.id}）")
        elif domain and _company_domain(c.website or "") == domain:
            warnings.append(f"已存在同域名公司「{c.name}」（{domain}，#{c.id}）")
    return warnings


@router.get("/companies/new")
def new_page(request: Request):
    return templates.TemplateResponse(
        request, "companies/form.html",
        page_ctx(request, "companies", company=None, warning="", values=None),
    )


@router.post("/companies/new")
def create_page(
    request: Request,
    name: str = Form(...),
    website: str = Form(""),
    country: str = Form(""),
    type: str = Form(""),
    source: str = Form(""),
    notes: str = Form(""),
    confirm_duplicate: str = Form(""),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    warnings = _duplicate_warnings(db, name, website)
    if warnings and confirm_duplicate not in ("1", "on", "true", "yes"):
        values = {"name": name, "website": website, "country": country,
                  "type": type, "source": source, "notes": notes}
        return templates.TemplateResponse(
            request, "companies/form.html",
            page_ctx(request, "companies", company=None,
                     warning="；".join(warnings) + "。如确认不是重复，勾选下方确认后可继续保存。",
                     values=values),
            status_code=400,
        )
    company = Company(
        name=name.strip(),
        website=website.strip(),
        country=country.strip(),
        type=type.strip(),
        source=source.strip(),
        notes=notes.strip(),
        owner_user_id=current_user.id,
    )
    db.add(company)
    db.commit()
    return RedirectResponse(url=f"/companies/{company.id}", status_code=303)



def _company_domain(website: str) -> str:
    """Bare host from a company website value, '' when unusable."""
    from urllib.parse import urlparse

    website = (website or "").strip()
    if not website:
        return ""
    host = urlparse(website if "://" in website else f"https://{website}").netloc
    host = host.lower().split("@")[-1].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def _company_mail_events(db: Session, company: Company) -> list[dict]:
    """Mail timeline events for a company, newest first (max 30).

    A message belongs to the company when the sync matcher linked it
    (company_id), or a company contact's email appears in sender /
    recipients, or the sender is at the company's own domain.
    """
    from sqlalchemy import or_

    from app.services.warmup_mail import is_warmup_message

    conditions = [Message.company_id == company.id]
    for person in company.people:
        email = (person.email or "").strip().lower()
        if email:
            like = f"%{email}%"
            conditions.append(Message.sender.ilike(like))
            conditions.append(Message.recipients.ilike(like))
    domain = _company_domain(company.website)
    if domain:
        conditions.append(Message.sender.ilike(f"%@{domain}"))
        conditions.append(Message.sender.ilike(f"%@{domain}>%"))
        conditions.append(Message.sender.ilike(f"%@{domain} %"))
    messages = (
        db.query(Message)
        .filter(Message.is_deleted == False, or_(*conditions))  # noqa: E712
        .order_by(Message.received_at.desc().nulls_last(), Message.id.desc())
        .limit(60)
        .all()
    )
    events = []
    seen: set[int] = set()
    for msg in messages:
        if msg.id in seen or is_warmup_message(msg):
            continue
        seen.add(msg.id)
        if msg.direction.value == "incoming":
            detail = f"来自 {msg.sender}"
        else:
            detail = f"发往 {msg.recipients}"
        events.append(
            {
                "when": msg.received_at or msg.created_at,
                "kind": "邮件",
                "label": msg.subject or "(无主题)",
                "detail": detail,
                "url": f"/mail/{msg.id}",
            }
        )
        if len(events) >= 30:
            break
    return events


def _phone_digits(value: str) -> str:
    import re

    return re.sub(r"\D", "", value or "")


def _company_whatsapp_events(db: Session, company: Company) -> list[dict]:
    """WhatsApp timeline events for a company, newest first (max 30).

    A message belongs to the company when intake linked it
    (company_id / person_id), or its wa_id matches a contact's
    phone number by digit suffix (wa_id carries the country code,
    stored phone numbers often do not).
    """
    from sqlalchemy import or_

    from app.models import WhatsappMessage
    from app.models.mail import MessageDirection

    person_ids = [p.id for p in company.people]
    conditions = [WhatsappMessage.company_id == company.id]
    if person_ids:
        conditions.append(WhatsappMessage.person_id.in_(person_ids))
    phone_suffixes = []
    for person in company.people:
        digits = _phone_digits(person.phone)
        if len(digits) >= 9:
            phone_suffixes.append(digits[-9:])
            conditions.append(WhatsappMessage.wa_id.like(f"%{digits[-9:]}"))
    messages = (
        db.query(WhatsappMessage)
        .filter(or_(*conditions))
        .order_by(
            WhatsappMessage.received_at.desc().nulls_last(),
            WhatsappMessage.id.desc(),
        )
        .limit(60)
        .all()
    )
    events = []
    seen: set[int] = set()
    for msg in messages:
        if msg.id in seen:
            continue
        linked = msg.company_id == company.id or (
            msg.person_id is not None and msg.person_id in person_ids
        )
        if not linked:
            wa_digits = _phone_digits(msg.wa_id)
            if not any(wa_digits.endswith(suffix) for suffix in phone_suffixes):
                continue
        seen.add(msg.id)
        incoming = msg.direction == MessageDirection.INCOMING
        label = (msg.body_text or "").strip()
        if len(label) > 80:
            label = label[:80] + "…"
        if not label:
            label = f"[{msg.msg_type}]"
        who = msg.customer_name or msg.wa_id
        events.append(
            {
                "when": msg.received_at or msg.created_at,
                "kind": "WhatsApp",
                "label": label,
                "detail": f"{'收到' if incoming else '发出'} · {who}",
                "url": f"/whatsapp/{msg.account_id}/{msg.wa_id}",
            }
        )
        if len(events) >= 30:
            break
    return events

def _timeline(db: Session, company: Company, opportunities, quotes, samples):
    """One chronological feed for a company: notes + opportunities +
    quotes + samples + tasks + mail (sync-matched, contact-email, and
    company-domain matches; warmup excluded) + WhatsApp (intake-linked
    or phone-matched)."""
    events = []
    opp_ids = [o.id for o in opportunities]

    for note in (
        db.query(Note)
        .filter(Note.company_id == company.id)
        .order_by(Note.recorded_at.desc())
        .all()
    ):
        who = ""
        if note.person_id:
            person = db.get(Person, note.person_id)
            who = person.name if person else ""
        if note.opportunity_id:
            opp = db.get(Opportunity, note.opportunity_id)
            who = (who + " · " + opp.title) if who and opp else (opp.title if opp else who)
        events.append(
            {
                "when": note.recorded_at,
                "kind": f"沟通 · {note.type.value}",
                "label": note.content,
                "detail": who,
                "url": None,
            }
        )
    for opp in opportunities:
        events.append(
            {
                "when": opp.created_at,
                "kind": "商机新建",
                "label": opp.title,
                "detail": f"阶段：{opp.stage.value}",
                "url": f"/opportunities/{opp.id}",
            }
        )
        if opp.updated_at and opp.updated_at != opp.created_at:
            events.append(
                {
                    "when": opp.updated_at,
                    "kind": "商机更新",
                    "label": opp.title,
                    "detail": f"当前阶段：{opp.stage.value}",
                    "url": f"/opportunities/{opp.id}",
                }
            )
    for quote in quotes:
        events.append(
            {
                "when": quote.created_at,
                "kind": "报价",
                "label": quote.quote_number,
                "detail": f"{quote.currency} {quote.total:,.2f}"
                if quote.total is not None
                else "",
                "url": f"/quotes/{quote.id}",
            }
        )
    for sample in samples:
        events.append(
            {
                "when": sample.created_at,
                "kind": "样品",
                "label": sample.product_name,
                "detail": f"数量 {sample.quantity}"
                + (f" · 快递 {sample.tracking_number}" if sample.tracking_number else ""),
                "url": f"/samples/{sample.id}",
            }
        )
    task_query = db.query(Task).filter(
        (Task.related_type == "company") & (Task.related_id == company.id)
    )
    if opp_ids:
        task_query = db.query(Task).filter(
            ((Task.related_type == "company") & (Task.related_id == company.id))
            | ((Task.related_type == "opportunity") & (Task.related_id.in_(opp_ids)))
        )
    for task in task_query.all():
        events.append(
            {
                "when": task.created_at,
                "kind": "任务",
                "label": task.title,
                "detail": "已完成" if task.status == TaskStatus.DONE else "待办",
                "url": "/tasks",
            }
        )
    # Mail events: sync-time company matches, plus read-time matches
    # by contact email or company domain for mail the sync matcher
    # missed. Warmup mail never appears on a customer timeline.
    events.extend(_company_mail_events(db, company))
    events.extend(_company_whatsapp_events(db, company))
    events.sort(key=lambda e: e["when"] or datetime.min, reverse=True)
    return events



def _company_tasks(db, company_id):
    from app.models import Task
    return (db.query(Task).filter(Task.related_type == "company",
            Task.related_id == company_id).order_by(Task.id.desc()).limit(20).all())


def _company_tags(db, company_id):
    from app.models import CustomerTag
    return db.query(CustomerTag).filter(CustomerTag.company_id == company_id).all()


def _pinned_notes(db, company_id):
    from app.models import Note
    return (db.query(Note).filter(Note.company_id == company_id,
            Note.pinned == True).order_by(Note.id.desc()).all())  # noqa: E712


def _staff_list(db):
    from app.models import User
    return db.query(User).filter(User.is_active == True).order_by(User.id).all()  # noqa: E712


def _company_aggregates(company, opportunities, quotes, samples):
    """Fixed related-record aggregates for the company page (borrowed
    idea: Twenty formula fields — we do fixed metrics, no engine).
    Amounts grouped by currency, never mixed; empty = honest 暂无."""
    live = [o for o in opportunities if not getattr(o, "deleted_at", None)]
    won = [o for o in live if o.stage.value == "成交"]
    open_ = [o for o in live if o.stage.value not in ("成交", "丢单")]

    def by_currency(rows):
        totals = {}
        for o in rows:
            if o.amount is not None:
                cur = o.currency or "USD"
                totals[cur] = totals.get(cur, 0.0) + float(o.amount)
        return [
            f"{cur} {amt:,.2f}" for cur, amt in sorted(totals.items())
        ]

    latest_quote = max(quotes, key=lambda q: q.created_at or q.id, default=None)
    latest_sample = max(samples, key=lambda s: s.created_at or s.id, default=None)
    return {
        "people_count": len(company.people or []),
        "opp_total": len(live),
        "opp_open": len(open_),
        "opp_won": len(won),
        "won_amounts": by_currency(won),
        "open_amounts": by_currency(open_),
        "quote_count": len(quotes),
        "latest_quote": latest_quote,
        "sample_count": len(samples),
        "latest_sample": latest_sample,
    }


def _merge_candidates(db, company):
    return (db.query(Company).filter(Company.id != company.id)
            .order_by(Company.name).limit(200).all())

@router.get("/companies/{company_id}")
def detail_page(request: Request, company_id: int, db: Session = Depends(get_db)):
    company = db.get(Company, company_id)
    from app.services.permissions import owner_visible
    viewer = getattr(request.state, "user", None)
    if company is None or company.deleted_at or not owner_visible(company, viewer):
        return RedirectResponse(url="/companies", status_code=303)
    if viewer is not None and getattr(viewer, "is_sales", False):
        log_audit(db, viewer, "view", "company", company.id, company.name,
                  request.client.host if request.client else "")
    opportunities = (
        db.query(Opportunity)
        .filter(Opportunity.company_id == company_id)
        .order_by(Opportunity.id.desc())
        .all()
    )
    opp_ids = [o.id for o in opportunities]
    quotes = (
        db.query(Quote)
        .filter(Quote.opportunity_id.in_(opp_ids))
        .order_by(Quote.id.desc())
        .all()
        if opp_ids
        else []
    )
    samples = (
        db.query(Sample)
        .filter(Sample.opportunity_id.in_(opp_ids))
        .order_by(Sample.id.desc())
        .all()
        if opp_ids
        else []
    )
    return templates.TemplateResponse(
        request,
        "companies/detail.html",
        page_ctx(
            request,
            "companies",
            company=company,
            opportunities=opportunities,
            quotes=quotes,
            samples=samples,
            timeline=_timeline(db, company, opportunities, quotes, samples),
            agg=_company_aggregates(company, opportunities, quotes, samples),
            note_types=list(NoteType),
            company_tasks=_company_tasks(db, company_id),
            company_tags=_company_tags(db, company_id),
            pinned_notes=_pinned_notes(db, company_id),
            staff=_staff_list(db),
            merge_candidates=_merge_candidates(db, company),
        ),
    )


@router.post("/companies/{company_id}/notes")
def add_note_page(
    request: Request,
    company_id: int,
    type: str = Form("备注"),
    content: str = Form(...),
    person_id: str = Form(""),
    opportunity_id: str = Form(""),
    recorded_at: str = Form(""),
    db: Session = Depends(get_db),
):
    company = db.get(Company, company_id)
    if company is None:
        return RedirectResponse(url="/companies", status_code=303)
    if not content.strip():
        return RedirectResponse(url=f"/companies/{company_id}", status_code=303)
    try:
        note_type = NoteType(type)
    except ValueError:
        note_type = NoteType.NOTE
    recorded = None
    if recorded_at.strip():
        try:
            recorded = datetime.fromisoformat(recorded_at.strip())
        except ValueError:
            recorded = None
    note = Note(
        company_id=company_id,
        person_id=parse_int(person_id),
        opportunity_id=parse_int(opportunity_id),
        type=note_type,
        content=content.strip(),
        recorded_at=recorded or datetime.utcnow(),
    )
    author = getattr(request.state, "user", None)
    note.author_user_id = author.id if author else None
    db.add(note)
    db.flush()
    # @mention colleagues in internal notes -> notification center.
    from app.models import User as _User
    from app.services.functional import notify as _notify
    for colleague in db.query(_User).filter(_User.is_active == True).all():  # noqa: E712
        if author and colleague.id == author.id:
            continue
        names = [colleague.display_name, colleague.email.split("@")[0]]
        if any(n and f"@{n}" in content for n in names):
            _notify(db, colleague.id, "mention",
                    f"备注里@你：{company.name}", content.strip()[:120],
                    f"/companies/{company_id}",
                    dedupe_key=f"note-mention:{note.id}:{colleague.id}")
    db.commit()
    return RedirectResponse(url=f"/companies/{company_id}", status_code=303)


@router.get("/companies/{company_id}/edit")
def edit_page(request: Request, company_id: int, db: Session = Depends(get_db)):
    company = db.get(Company, company_id)
    if company is None:
        return RedirectResponse(url="/companies", status_code=303)
    return templates.TemplateResponse(
        request, "companies/form.html",
        page_ctx(request, "companies", company=company, warning="", values=None),
    )


@router.post("/companies/{company_id}/edit")
def update_page(
    company_id: int,
    name: str = Form(...),
    website: str = Form(""),
    country: str = Form(""),
    type: str = Form(""),
    source: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    company = db.get(Company, company_id)
    if company is None:
        return RedirectResponse(url="/companies", status_code=303)
    company.name = name.strip()
    company.website = website.strip()
    company.country = country.strip()
    company.type = type.strip()
    company.source = source.strip()
    company.notes = notes.strip()
    db.commit()
    return RedirectResponse(url=f"/companies/{company.id}", status_code=303)


@router.post("/companies/{company_id}/delete")
def delete_page(company_id: int, db: Session = Depends(get_db), admin=Depends(get_admin_user)):
    company = db.get(Company, company_id)
    if company is not None:
        log_audit(db, admin, "delete", "company", company.id, company.name)
        db.delete(company)
        db.commit()
    return RedirectResponse(url="/companies", status_code=303)


# ---- JSON API ----

@router.get("/api/companies")
def api_list(
    q: str | None = None,
    type: str | None = None,
    country: str | None = None,
    db: Session = Depends(get_db),
):
    return [_serialize(c) for c in _apply_filters(db, q, type, country).all()]


@router.get("/api/companies/{company_id}")
def api_get(company_id: int, db: Session = Depends(get_db)):
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="not found")
    return _serialize(company)


@router.post("/api/companies", status_code=201)
def api_create(payload: dict, db: Session = Depends(get_db),
               current_user=Depends(get_current_user)):
    warnings = _duplicate_warnings(
        db, payload.get("name") or "", payload.get("website") or "")
    company = Company(
        name=(payload.get("name") or "").strip(),
        website=(payload.get("website") or "").strip(),
        country=(payload.get("country") or "").strip(),
        type=(payload.get("type") or "").strip(),
        source=(payload.get("source") or "").strip(),
        notes=(payload.get("notes") or "").strip(),
        owner_user_id=current_user.id,
    )
    if not company.name:
        raise HTTPException(status_code=400, detail="name is required")
    db.add(company)
    db.commit()
    db.refresh(company)
    out = _serialize(company)
    out["warnings"] = warnings
    return out


@router.put("/api/companies/{company_id}")
def api_update(company_id: int, payload: dict, db: Session = Depends(get_db)):
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="not found")
    for field in ("name", "website", "country", "type", "source", "notes"):
        if field in payload:
            setattr(company, field, (payload[field] or "").strip())
    db.commit()
    return _serialize(company)


@router.delete("/api/companies/{company_id}")
def api_delete(company_id: int, db: Session = Depends(get_db), admin=Depends(get_admin_user)):
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="not found")
    db.delete(company)
    db.commit()
    return {"deleted": company_id}
