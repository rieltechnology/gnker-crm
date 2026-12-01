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
from app.models import (
    AcquisitionCandidate,
    AcquisitionLead,
    CandidateAIFit,
    CandidateStatus,
    LeadStatus,
    OutreachSequence,
    SequenceStatus,
)
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query
from app.services import acquisition as acq
from app.services import candidate_ai
from app.services import candidate_mining as mining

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
    pending_candidates = (
        db.query(AcquisitionCandidate)
        .filter(AcquisitionCandidate.status == CandidateStatus.PENDING)
        .count()
    )
    return templates.TemplateResponse(
        request,
        "acquisition/dashboard.html",
        page_ctx(
            request,
            "acquisition",
            stats=stats,
            pagination=pagination,
            sequences=sequences,
            pending_candidates=pending_candidates,
            lead_labels=LeadStatus.LABELS,
            seq_labels={
                SequenceStatus.ACTIVE: "进行中",
                SequenceStatus.PAUSED: "已暂停",
                SequenceStatus.REPLIED: "已回复",
                SequenceStatus.COMPLETED: "已完成",
            },
            from_email=acq.resolve_from_email(db),
        ),
    )


@router.get("/acquisition/candidates")
def candidates_page(
    request: Request, status: str = "pending", ai: str = "",
    notice: str = "", db: Session = Depends(get_db),
):
    """Review queue for search-mined candidates.

    Default filter is pending; ?status=all shows every status.
    ?ai=likely shows only candidates Agnes judged likely
    distributors. Rows sort by AI score first (unscreened last),
    then keyword score, then discovery time. Approval reuses the
    phase-1 import path (Company + Person + Opportunity at 询盘,
    lead in status new, no sequence — candidates carry no contact
    email); rejection keeps the row so the same domain is never
    mined again.
    """
    query = db.query(AcquisitionCandidate).order_by(
        AcquisitionCandidate.ai_score.desc().nulls_last(),
        AcquisitionCandidate.score.desc(),
        AcquisitionCandidate.discovered_at.desc(),
    )
    if status in CandidateStatus.ALL:
        query = query.filter(AcquisitionCandidate.status == status)
    elif status != "all":
        status = "pending"
        query = query.filter(AcquisitionCandidate.status == status)
    ai_filter = ai if ai == "likely" else ""
    if ai_filter:
        query = query.filter(
            AcquisitionCandidate.ai_fit == CandidateAIFit.LIKELY
        )
    pagination = paginate_query(query, request)
    counts = {
        s: db.query(AcquisitionCandidate)
        .filter(AcquisitionCandidate.status == s)
        .count()
        for s in CandidateStatus.ALL
    }
    return templates.TemplateResponse(
        request,
        "acquisition/candidates.html",
        page_ctx(
            request,
            "acquisition",
            pagination=pagination,
            status=status,
            counts=counts,
            candidate_labels=CandidateStatus.LABELS,
            ai_filter=ai_filter,
            ai_labels=CandidateAIFit.LABELS,
            ai_engine_labels=candidate_ai.ENGINE_DISPLAY,
            notice=notice,
        ),
    )


@router.post("/acquisition/candidates/{candidate_id}/rescreen")
def candidate_rescreen(
    candidate_id: int, engine: str = Form(default="agnes"),
    db: Session = Depends(get_db),
):
    """Re-run deep research on one pending candidate with the chosen
    engine ("agnes", "deepseek" or "custom") — for precision tests,
    the same candidate can be researched once per engine and the
    verdicts compared. On success the AI fields (including
    ai_engine) are replaced; on failure the old analysis stays
    untouched and the page reports it. Always a human action, never
    automatic."""
    candidate = (
        db.query(AcquisitionCandidate)
        .filter(AcquisitionCandidate.id == candidate_id)
        .first()
    )
    notice = ""
    if candidate is not None and candidate.status == CandidateStatus.PENDING:
        result = candidate_ai.screen_candidate(
            candidate.website,
            candidate.snippet or "",
            search_url=candidate_ai._result_url(candidate),
            engine=engine,
        )
        if result.get("screened"):
            candidate_ai.apply_result(candidate, result)
            db.add(candidate)
            db.commit()
            notice = "rescreened"
        else:
            notice = "rescreen-failed"
    url = "/acquisition/candidates?status=pending"
    if notice:
        url += f"&notice={notice}"
    return RedirectResponse(url=url, status_code=303)


@router.post("/acquisition/candidates/{candidate_id}/approve")
def candidate_approve(candidate_id: int, db: Session = Depends(get_db)):
    candidate = (
        db.query(AcquisitionCandidate)
        .filter(AcquisitionCandidate.id == candidate_id)
        .first()
    )
    if candidate is not None:
        mining.approve_candidate(db, candidate)
    return RedirectResponse(url="/acquisition/candidates?status=pending", status_code=303)


@router.post("/acquisition/candidates/{candidate_id}/reject")
def candidate_reject(candidate_id: int, db: Session = Depends(get_db)):
    candidate = (
        db.query(AcquisitionCandidate)
        .filter(AcquisitionCandidate.id == candidate_id)
        .first()
    )
    if candidate is not None:
        mining.reject_candidate(db, candidate)
    return RedirectResponse(url="/acquisition/candidates?status=pending", status_code=303)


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


@router.post("/acquisition/import/customs/preview")
async def customs_import_preview(
    request: Request,
    db: Session = Depends(get_db),
    payload: str = Form(default=""),
    file: UploadFile | None = None,
):
    """Preview a customs-name import: rows only ever land in the
    candidate queue (pending) for AI screening + enrichment — never
    as leads, never into a sequence."""
    text = (payload or "").strip()
    if file is not None and file.filename:
        raw = await file.read()
        text = raw.decode("utf-8-sig", errors="replace")
    try:
        rows = acq.parse_customs_payload(text)
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "acquisition/import.html",
            page_ctx(
                request, "acquisition", error=str(e), customs_payload=text
            ),
            status_code=400,
        )
    preview = acq.preview_customs_import(db, rows)
    return templates.TemplateResponse(
        request,
        "acquisition/import.html",
        page_ctx(
            request,
            "acquisition",
            customs_preview=preview,
            customs_payload=text,
            customs_new_count=sum(1 for p in preview if p["status"] == "new"),
        ),
    )


@router.post("/acquisition/import/customs/confirm")
async def customs_import_confirm(
    request: Request,
    db: Session = Depends(get_db),
    payload: str = Form(default=""),
    file: UploadFile | None = None,
):
    text = (payload or "").strip()
    if file is not None and file.filename:
        raw = await file.read()
        text = raw.decode("utf-8-sig", errors="replace")
    try:
        rows = acq.parse_customs_payload(text)
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "acquisition/import.html",
            page_ctx(
                request, "acquisition", error=str(e), customs_payload=text
            ),
            status_code=400,
        )
    result = acq.confirm_customs_import(db, rows)
    return templates.TemplateResponse(
        request,
        "acquisition/import.html",
        page_ctx(
            request,
            "acquisition",
            customs_result=result,
            customs_payload=text,
        ),
    )


@router.post("/acquisition/candidates/{candidate_id}/enrich")
def candidate_enrich(candidate_id: int, db: Session = Depends(get_db)):
    """Enrich one pending, screened, high-fit candidate (human
    action): crawl the site, verify with Hunter when configured,
    record public LinkedIn links. The result is shown on the card
    for the reviewer — nothing is auto-imported and no mail is
    sent."""
    from app.services import enrichment

    candidate = (
        db.query(AcquisitionCandidate)
        .filter(AcquisitionCandidate.id == candidate_id)
        .first()
    )
    notice = ""
    if candidate is not None and candidate.status == CandidateStatus.PENDING:
        outcome = enrichment.enrich_candidate(db, candidate)
        reason = outcome.get("reason") or ""
        if outcome.get("enriched"):
            notice = "enriched"
        elif reason == "not-screened":
            notice = "enrich-not-screened"
        elif reason == "not-high-fit":
            notice = "enrich-not-high-fit"
        elif reason == "no-email":
            notice = "enrich-no-email"
        else:
            notice = "enrich-failed"
    url = "/acquisition/candidates?status=pending"
    if notice:
        url += f"&notice={notice}"
    return RedirectResponse(url=url, status_code=303)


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
