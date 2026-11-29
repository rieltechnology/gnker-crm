"""Acquisition — overseas lead generation (phase 1 pilot).

Dashboard (/acquisition), lead import (/acquisition/import) and the
public one-click unsubscribe (/acquisition/unsubscribe). Sequences
themselves run in the worker; this router only shows and manages them.
"""

from fastapi import APIRouter, Depends, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import AcquisitionLead, LeadStatus, OutreachSequence, SequenceStatus
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query
from app.services import acquisition as acq

router = APIRouter(tags=["acquisition"])


@router.get("/acquisition")
def acquisition_page(request: Request, db: Session = Depends(get_db)):
    acq.ensure_templates(db)
    stats = acq.dashboard_stats(db)
    pagination = paginate_query(
        db.query(AcquisitionLead).order_by(AcquisitionLead.created_at.desc()),
        request,
    )
    sequences = {
        s.lead_id: s for s in db.query(OutreachSequence).all()
    }
    return templates.TemplateResponse(
        request,
        "acquisition/dashboard.html",
        page_ctx(
            request,
            "acquisition",
            stats=stats,
            pagination=pagination,
            sequences=sequences,
            lead_labels=LeadStatus.LABELS,
            seq_labels={
                SequenceStatus.ACTIVE: "进行中",
                SequenceStatus.PAUSED: "已暂停",
                SequenceStatus.REPLIED: "已回复",
                SequenceStatus.COMPLETED: "已完成",
            },
            from_email=settings.acquisition_from_email,
        ),
    )


@router.get("/acquisition/import")
def import_page(request: Request):
    return templates.TemplateResponse(
        request,
        "acquisition/import.html",
        page_ctx(request, "acquisition"),
    )


@router.post("/acquisition/import/preview")
async def import_preview(
    request: Request,
    db: Session = Depends(get_db),
    payload: str = Form(default=""),
    source: str = Form(default="distributor-research"),
    file: UploadFile | None = None,
):
    text = (payload or "").strip()
    if file is not None and file.filename:
        raw = await file.read()
        text = raw.decode("utf-8-sig", errors="replace")
    try:
        rows = acq.parse_import_text(text)
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "acquisition/import.html",
            page_ctx(request, "acquisition", error=str(e), payload=text, source=source),
            status_code=400,
        )
    preview = acq.preview_import(db, rows)
    return templates.TemplateResponse(
        request,
        "acquisition/import.html",
        page_ctx(
            request,
            "acquisition",
            preview=preview,
            payload=text,
            source=source,
            new_count=sum(1 for p in preview if p["status"] == "new"),
        ),
    )


@router.post("/acquisition/import/confirm")
async def import_confirm(
    request: Request,
    db: Session = Depends(get_db),
    payload: str = Form(default=""),
    source: str = Form(default="distributor-research"),
    file: UploadFile | None = None,
):
    text = (payload or "").strip()
    if file is not None and file.filename:
        raw = await file.read()
        text = raw.decode("utf-8-sig", errors="replace")
    try:
        rows = acq.parse_import_text(text)
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "acquisition/import.html",
            page_ctx(request, "acquisition", error=str(e), payload=text, source=source),
            status_code=400,
        )
    batch = acq.new_batch_id(db)
    result = acq.confirm_import(db, rows, batch, source_default=source)
    return templates.TemplateResponse(
        request,
        "acquisition/import.html",
        page_ctx(
            request,
            "acquisition",
            result=result,
            payload=text,
            source=source,
        ),
    )


@router.post("/acquisition/{lead_id}/pause")
def sequence_pause(lead_id: int, db: Session = Depends(get_db)):
    seq = (
        db.query(OutreachSequence)
        .filter(OutreachSequence.lead_id == lead_id)
        .first()
    )
    if seq is not None and seq.status == SequenceStatus.ACTIVE:
        seq.status = SequenceStatus.PAUSED
        db.add(seq)
        db.commit()
    return RedirectResponse(url="/acquisition", status_code=303)


@router.post("/acquisition/{lead_id}/resume")
def sequence_resume(lead_id: int, db: Session = Depends(get_db)):
    seq = (
        db.query(OutreachSequence)
        .filter(OutreachSequence.lead_id == lead_id)
        .first()
    )
    if seq is not None and seq.status == SequenceStatus.PAUSED:
        from datetime import datetime

        seq.status = SequenceStatus.ACTIVE
        # Resume from now: a step whose time already passed goes out
        # on the next hourly worker run instead of firing a burst.
        seq.next_send_at = datetime.utcnow()
        db.add(seq)
        db.commit()
    return RedirectResponse(url="/acquisition", status_code=303)


@router.post("/acquisition/detect-replies")
def detect_replies_now(db: Session = Depends(get_db)):
    acq.detect_replies(db)
    return RedirectResponse(url="/acquisition", status_code=303)


@router.get("/acquisition/unsubscribe")
def unsubscribe_page(
    request: Request, lead_id: int = 0, sig: str = "", db: Session = Depends(get_db)
):
    """Public one-click unsubscribe (no login): marks the lead dead and
    pauses its sequence. The link is signed with an HMAC token, so only
    the recipient of that lead's mail can use it."""
    lead = (
        db.query(AcquisitionLead).filter(AcquisitionLead.id == lead_id).first()
        if lead_id
        else None
    )
    if lead is None or not acq.verify_unsubscribe_token(lead_id, sig):
        return templates.TemplateResponse(
            request,
            "acquisition/unsubscribed.html",
            {
                "request": request,
                "app_name": settings.app_name,
                "company_name": settings.company_name,
                "ok": False,
            },
            status_code=400,
        )
    lead.status = LeadStatus.DEAD
    db.add(lead)
    seq = (
        db.query(OutreachSequence)
        .filter(OutreachSequence.lead_id == lead.id)
        .first()
    )
    if seq is not None and seq.status in (
        SequenceStatus.ACTIVE,
        SequenceStatus.PAUSED,
    ):
        seq.status = SequenceStatus.PAUSED
        seq.next_send_at = None
        db.add(seq)
    db.commit()
    return templates.TemplateResponse(
        request,
        "acquisition/unsubscribed.html",
        {
            "request": request,
            "app_name": settings.app_name,
            "company_name": settings.company_name,
            "ok": True,
        },
    )
