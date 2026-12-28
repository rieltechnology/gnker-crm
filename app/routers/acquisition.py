"""Acquisition — overseas lead generation (phase 1 pilot).

Dashboard (/acquisition), lead import (/acquisition/import) and the
public one-click unsubscribe (/acquisition/unsubscribe). Sequences
themselves run in the worker; this router only shows and manages them.
"""

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import (
    AcquisitionCandidate,
    User,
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
from app.services import customs_sources
from app.services import leads_workbench as wb
from app.services.auth import get_current_user, get_manager_or_admin

router = APIRouter(tags=["acquisition"])


def _funnel_ctx(db):
    from app.services import funnel

    return {
        "acquisition": funnel.acquisition_funnel(db),
        "ab": funnel.ab_stats(db),
        "hot": funnel.hot_leads(db),
        "dup_companies": funnel.duplicate_company_suggestions(db, limit=5),
        "temp_labels": funnel.TEMP_LABELS,
    }

MAX_IMPORT_BYTES = 5 * 1024 * 1024  # 5MB import cap (file or pasted text)


async def _read_import_text(payload: str, file) -> str:
    """Import text from the paste box or the uploaded file, size-capped."""
    text = (payload or "").strip()
    if len(text.encode("utf-8")) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="导入内容超过 5MB 上限，请拆分后再导入")
    if file is not None and file.filename:
        raw = await file.read(MAX_IMPORT_BYTES + 1)
        if len(raw) > MAX_IMPORT_BYTES:
            raise HTTPException(
                status_code=413, detail="导入文件超过 5MB 上限，请拆分后再导入"
            )
        text = raw.decode("utf-8-sig", errors="replace")
    return text




@router.get("/acquisition")
def acquisition_page(
    request: Request, notice: str = "", db: Session = Depends(get_db)
):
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
    from app.services import icp as icp_service

    icp_profile = icp_service.load_icp(db)
    high_threshold = int(icp_profile.get("auto_enrich_threshold", 60))
    engine = {
        "pending": pending_candidates,
        "screened": db.query(AcquisitionCandidate).filter(
            AcquisitionCandidate.status == CandidateStatus.PENDING,
            AcquisitionCandidate.ai_screened_at.isnot(None),
        ).count(),
        "enriched": db.query(AcquisitionCandidate).filter(
            AcquisitionCandidate.status == CandidateStatus.PENDING,
            AcquisitionCandidate.enrich_status.in_(["verified", "mx_ok"]),
        ).count(),
        "high": db.query(AcquisitionCandidate).filter(
            AcquisitionCandidate.status == CandidateStatus.PENDING,
            AcquisitionCandidate.icp_score >= high_threshold,
        ).count(),
        "imported": db.query(AcquisitionCandidate).filter(
            AcquisitionCandidate.status == CandidateStatus.IMPORTED
        ).count(),
        "mining_enabled": mining.effective_mining_enabled(db),
        "mining_interval": mining.effective_mining_interval_hours(db),
        "queries_count": len(mining.effective_queries(db)),
        "top": db.query(AcquisitionCandidate).filter(
            AcquisitionCandidate.status == CandidateStatus.PENDING
        ).order_by(
            AcquisitionCandidate.icp_score.desc(),
            AcquisitionCandidate.discovered_at.desc(),
        ).limit(8).all(),
    }
    waiting_sequences = sum(
        1 for s in sequences.values()
        if s.status == SequenceStatus.PAUSED and s.current_step == 1
    )
    # Workbench summary (2026-12-18): the full leads table moved
    # to /acquisition/leads; the dashboard keeps queue counts,
    # the exception list and a short recent preview.
    wb_counts = wb.queue_counts(db)
    exceptions = wb.list_leads(db, queue="needs_action")[:5]
    recent_leads = wb.list_leads(db, sort="updated")[:5]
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
            engine=engine,
            icp_profile=icp_profile,
            outreach_enabled=acq.outreach_enabled(db),
            outreach_daily_cap=acq.outreach_daily_cap(db),
            waiting_sequences=waiting_sequences,
            wb_counts=wb_counts,
            queue_labels=wb.QUEUE_LABELS,
            exceptions=exceptions,
            recent_leads=recent_leads,
            notice=notice,
            lead_labels=LeadStatus.LABELS,
            seq_labels={
                SequenceStatus.ACTIVE: "进行中",
                SequenceStatus.PAUSED: "已暂停",
                SequenceStatus.REPLIED: "已回复",
                SequenceStatus.COMPLETED: "已完成",
            },
            from_email=acq.resolve_from_email(db),
            funnel=_funnel_ctx(db),
        ),
    )


@router.get("/acquisition/candidates")
def candidates_page(
    request: Request, status: str = "pending", ai: str = "",
    tier: str = "", notice: str = "", db: Session = Depends(get_db),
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
        AcquisitionCandidate.icp_score.desc(),
        AcquisitionCandidate.ai_score.desc().nulls_last(),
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
    from app.services import icp as icp_service

    icp_profile = icp_service.load_icp(db)
    tier_filter = tier if tier in ("1", "2", "0") else ""
    if tier_filter:
        wanted = int(tier_filter)
        rows = query.all()
        rows = [c for c in rows if icp_service.tier_of(c.country, icp_profile) == wanted]
        from app.routers.common import paginate_list

        pagination = paginate_list(rows, request)
    else:
        pagination = paginate_query(query, request)
    counts = {
        s: db.query(AcquisitionCandidate)
        .filter(AcquisitionCandidate.status == s)
        .count()
        for s in CandidateStatus.ALL
    }
    # Impact counts for the bulk-rule confirm dialogs (same filters
    # as candidates_bulk, so the number shown is the number hit).
    approve_threshold = int(icp_profile.get("approve_threshold", 70))
    reject_threshold = int(icp_profile.get("auto_reject_threshold", 20))
    approve_high_count = (
        db.query(AcquisitionCandidate)
        .filter(
            AcquisitionCandidate.status == CandidateStatus.PENDING,
            AcquisitionCandidate.icp_score >= approve_threshold,
        )
        .count()
    )
    reject_low_count = (
        db.query(AcquisitionCandidate)
        .filter(
            AcquisitionCandidate.status == CandidateStatus.PENDING,
            AcquisitionCandidate.icp_score < reject_threshold,
            AcquisitionCandidate.ai_fit == "not_fit",
        )
        .count()
    )
    return templates.TemplateResponse(
        request,
        "acquisition/candidates.html",
        page_ctx(
            request,
            "acquisition_candidates",
            pagination=pagination,
            status=status,
            counts=counts,
            candidate_labels=CandidateStatus.LABELS,
            ai_filter=ai_filter,
            tier_filter=tier_filter,
            icp_profile=icp_profile,
            approve_high_count=approve_high_count,
            reject_low_count=reject_low_count,
            ai_labels=CandidateAIFit.LABELS,
            ai_engine_labels=candidate_ai.ENGINE_DISPLAY,
            notice=notice,
            cand_flags=_cand_flags(db, pagination),
            cand_links=_cand_links(db, pagination),
            approved_opp=_approved_opp(request, db),
        ),
    )


def _cand_links(db, pagination):
    """candidate id -> {company_id, opportunity_id} for approved
    cards. Batch4 approvals store the ids on the candidate; older
    approvals fall back to the lead created for the same company
    name/website (only when it has a deal)."""
    links = {}
    for cand in getattr(pagination, "items", []) or []:
        if cand.company_id or cand.opportunity_id:
            links[cand.id] = {
                "company_id": cand.company_id,
                "opportunity_id": cand.opportunity_id,
            }
        elif cand.status == CandidateStatus.IMPORTED:
            lead = (
                db.query(AcquisitionLead)
                .filter(
                    AcquisitionLead.company_name == cand.company_name,
                    AcquisitionLead.opportunity_id.isnot(None),
                )
                .order_by(AcquisitionLead.id.desc())
                .first()
            )
            if lead is not None:
                links[cand.id] = {
                    "company_id": lead.company_id,
                    "opportunity_id": lead.opportunity_id,
                }
    return links


def _approved_opp(request, db):
    """Approval-result banner data (?notice=approved&opp=<id>)."""
    from app.models import Company, Opportunity

    raw = request.query_params.get("opp") or ""
    if not raw.isdigit():
        return None
    opp = db.get(Opportunity, int(raw))
    if opp is None:
        return None
    company = db.get(Company, opp.company_id)
    return {"opp": opp, "company": company}


def _cand_flags(db, pagination):
    from app.services import funnel

    items = getattr(pagination, "items", []) or []
    return funnel.candidate_flags(db, items)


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
        # A human rescreen starts the retry budget fresh.
        candidate_ai.reset_screen_retry(candidate)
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
            candidate_ai.apply_screen_failure(candidate, result)
            db.add(candidate)
            db.commit()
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
        result = mining.approve_candidate(db, candidate)
        opp_id = result.get("opportunity_id") or candidate.opportunity_id
        if opp_id:
            # Approval result: land on the imported list with a
            # banner linking straight to the new deal/company.
            return RedirectResponse(
                url=f"/acquisition/candidates?status=imported"
                    f"&notice=approved&opp={opp_id}",
                status_code=303)
        if candidate.status == CandidateStatus.REJECTED:
            return RedirectResponse(
                url="/acquisition/candidates?status=pending"
                    "&notice=approve-duplicate",
                status_code=303)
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



@router.post("/acquisition/candidates/bulk")
async def candidates_bulk(
    request: Request, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    """Bulk review actions: approve / reject / restore the checked
    candidates, or apply a threshold rule to all pending rows.
    Approval reuses the single-candidate path; nothing here sends
    mail (sequences start paused and need an explicit start)."""
    form = await request.form()
    action = (form.get("action") or "").strip()
    rule = (form.get("rule") or "").strip()
    from app.services import icp as icp_service

    icp_profile = icp_service.load_icp(db)
    if rule in ("approve_high", "reject_low"):
        threshold = int(
            icp_profile.get(
                "approve_threshold" if rule == "approve_high"
                else "auto_reject_threshold",
                70 if rule == "approve_high" else 20,
            )
        )
        query = db.query(AcquisitionCandidate).filter(
            AcquisitionCandidate.status == CandidateStatus.PENDING
        )
        if rule == "approve_high":
            query = query.filter(
                AcquisitionCandidate.icp_score >= threshold
            )
        else:
            query = query.filter(
                AcquisitionCandidate.icp_score < threshold,
                AcquisitionCandidate.ai_fit == "not_fit",
            )
        targets = query.all()
        action = "approve" if rule == "approve_high" else "reject"
    else:
        ids = []
        for raw in form.getlist("ids"):
            try:
                ids.append(int(raw))
            except (TypeError, ValueError):
                continue
        targets = (
            db.query(AcquisitionCandidate)
            .filter(AcquisitionCandidate.id.in_(ids))
            .all()
            if ids else []
        )
    if action == "screen":
        from app.services import funnel

        result = funnel.bulk_screen_candidates(
            db, [c.id for c in targets])
        return RedirectResponse(
            f"/acquisition/candidates?notice=bulk-screen-{result['screened']}",
            status_code=303,
        )
    done = 0
    for candidate in targets:
        try:
            if action == "approve" and candidate.status == CandidateStatus.PENDING:
                mining.approve_candidate(db, candidate)
                done += 1
            elif action == "reject" and candidate.status == CandidateStatus.PENDING:
                mining.reject_candidate(db, candidate)
                done += 1
            elif action == "restore" and candidate.status == CandidateStatus.REJECTED:
                candidate.status = CandidateStatus.PENDING
                candidate.reviewed_at = None
                db.add(candidate)
                done += 1
        except Exception:
            db.rollback()
    if action == "restore":
        db.commit()
    return RedirectResponse(
        f"/acquisition/candidates?notice=bulk-{action}-{done}",
        status_code=303,
    )


@router.post("/acquisition/sequences/start")
async def sequences_start(
    request: Request, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    """Start paused sequences (staggered by the daily cap). Sending
    still requires the outreach switch to be on."""
    form = await request.form()
    ids = []
    for raw in form.getlist("lead_ids"):
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    acq.start_sequences(db, ids or None)
    return RedirectResponse("/acquisition?notice=seq-started", status_code=303)

@router.get("/acquisition/customs-sources")
def customs_sources_page(request: Request, db: Session = Depends(get_db)):
    """Free customs source registry: 8 cards, preset HS queries,
    pull cadence bookkeeping. Manual pull only, no scraping."""
    cards = customs_sources.registry(db)
    return templates.TemplateResponse(
        request,
        "acquisition/customs_sources.html",
        page_ctx(request, "customs_sources", cards=cards,
                 due_count=sum(1 for c in cards if c["due"])),
    )


@router.post("/acquisition/customs-sources/{key}/mark-pulled")
def customs_source_mark_pulled(
    key: str, output_count: int = Form(default=0),
    db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    try:
        customs_sources.mark_pulled(db, key, output_count)
    except ValueError:
        raise HTTPException(404, "unknown customs source")
    return RedirectResponse("/acquisition/customs-sources", status_code=303)


@router.post("/acquisition/customs-sources/{key}/account-status")
def customs_source_account_status(
    key: str, account_status: str = Form(default=""),
    db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    try:
        customs_sources.set_account_status(db, key, account_status)
    except ValueError:
        raise HTTPException(404, "unknown customs source")
    return RedirectResponse("/acquisition/customs-sources", status_code=303)


@router.get("/acquisition/import")
def import_page(request: Request, source: str = ""):
    return templates.TemplateResponse(
        request,
        "acquisition/import.html",
        page_ctx(request, "acquisition_import",
                 customs_source=customs_sources.normalize_source(source),
                 customs_sources_list=customs_sources.SOURCES),
    )


@router.post("/acquisition/import/preview")
async def import_preview(
    request: Request,
    db: Session = Depends(get_db),
    payload: str = Form(default=""),
    source: str = Form(default="distributor-research"),
    file: UploadFile | None = None,
    _manager: User = Depends(get_manager_or_admin),
):
    text = await _read_import_text(payload, file)
    try:
        rows = acq.parse_import_text(text)
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "acquisition/import.html",
            page_ctx(request, "acquisition_import", error=str(e), payload=text, source=source),
            status_code=400,
        )
    preview = acq.preview_import(db, rows)
    return templates.TemplateResponse(
        request,
        "acquisition/import.html",
        page_ctx(
            request,
            "acquisition_import",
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
    _manager: User = Depends(get_manager_or_admin),
):
    text = await _read_import_text(payload, file)
    try:
        rows = acq.parse_import_text(text)
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "acquisition/import.html",
            page_ctx(request, "acquisition_import", error=str(e), payload=text, source=source),
            status_code=400,
        )
    batch = acq.new_batch_id(db)
    result = acq.confirm_import(db, rows, batch, source_default=source)
    return templates.TemplateResponse(
        request,
        "acquisition/import.html",
        page_ctx(
            request,
            "acquisition_import",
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
    source: str = Form(default="customs-data"),
    file: UploadFile | None = None,
    _manager: User = Depends(get_manager_or_admin),
):
    """Preview a customs-name import: rows only ever land in the
    candidate queue (pending) for AI screening + enrichment — never
    as leads, never into a sequence."""
    text = await _read_import_text(payload, file)
    try:
        rows = acq.parse_customs_payload(text)
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "acquisition/import.html",
            page_ctx(
                request, "acquisition_import", error=str(e), customs_payload=text,
                customs_source=customs_sources.normalize_source(source),
                customs_sources_list=customs_sources.SOURCES,
            ),
            status_code=400,
        )
    preview = acq.preview_customs_import(db, rows)
    return templates.TemplateResponse(
        request,
        "acquisition/import.html",
        page_ctx(
            request,
            "acquisition_import",
            customs_preview=preview,
            customs_payload=text,
            customs_new_count=sum(1 for p in preview if p["status"] == "new"),
            customs_source=customs_sources.normalize_source(source),
            customs_sources_list=customs_sources.SOURCES,
        ),
    )


@router.post("/acquisition/import/customs/confirm")
async def customs_import_confirm(
    request: Request,
    db: Session = Depends(get_db),
    payload: str = Form(default=""),
    source: str = Form(default="customs-data"),
    file: UploadFile | None = None,
    _manager: User = Depends(get_manager_or_admin),
):
    text = await _read_import_text(payload, file)
    try:
        rows = acq.parse_customs_payload(text)
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "acquisition/import.html",
            page_ctx(
                request, "acquisition_import", error=str(e), customs_payload=text,
                customs_source=customs_sources.normalize_source(source),
                customs_sources_list=customs_sources.SOURCES,
            ),
            status_code=400,
        )
    result = acq.confirm_customs_import(db, rows, source=source)
    return templates.TemplateResponse(
        request,
        "acquisition/import.html",
        page_ctx(
            request,
            "acquisition_import",
            customs_result=result,
            customs_payload=text,
            customs_source=customs_sources.normalize_source(source),
            customs_sources_list=customs_sources.SOURCES,
        ),
    )


@router.post("/acquisition/candidates/{candidate_id}/enrich")
def candidate_enrich(
    candidate_id: int, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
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
def sequence_pause(
    lead_id: int, back: str = Form(default=""), db: Session = Depends(get_db)
):
    seq = (
        db.query(OutreachSequence)
        .filter(OutreachSequence.lead_id == lead_id)
        .first()
    )
    if seq is not None and seq.status == SequenceStatus.ACTIVE:
        seq.status = SequenceStatus.PAUSED
        db.add(seq)
        db.commit()
    return RedirectResponse(url=_back_url(back, "paused"), status_code=303)


@router.post("/acquisition/{lead_id}/resume")
def sequence_resume(
    lead_id: int, back: str = Form(default=""), db: Session = Depends(get_db)
):
    seq = (
        db.query(OutreachSequence)
        .filter(OutreachSequence.lead_id == lead_id)
        .first()
    )
    lead = db.get(AcquisitionLead, lead_id)
    if lead is not None and lead.status == LeadStatus.DEAD:
        # Unsubscribed is terminal: resume must never re-activate it.
        return RedirectResponse(url=_back_url(back, "unsubscribed"), status_code=303)
    if seq is not None and seq.status == SequenceStatus.PAUSED:
        from datetime import datetime

        seq.status = SequenceStatus.ACTIVE
        # Resume from now: a step whose time already passed goes out
        # on the next hourly worker run instead of firing a burst.
        seq.next_send_at = datetime.utcnow()
        db.add(seq)
        db.commit()
    return RedirectResponse(url=_back_url(back, "resumed"), status_code=303)


@router.post("/acquisition/detect-replies")
def detect_replies_now(db: Session = Depends(get_db)):
    acq.detect_replies(db)
    acq.detect_bounces(db)
    return RedirectResponse(url="/acquisition", status_code=303)


def _back_url(back: str, notice: str) -> str:
    """Redirect target after a lead action: the workbench (with
    its filters) when the form came from there, else the
    dashboard. Only local /acquisition paths are honored."""
    from urllib.parse import quote

    base = back if back.startswith("/acquisition") else "/acquisition"
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}notice={quote(notice)}"


@router.post("/acquisition/{lead_id}/custom-step1")
def lead_custom_step1(
    lead_id: int,
    action: str = Form(default="save"),
    subject: str = Form(default=""),
    body: str = Form(default=""),
    back: str = Form(default=""),
    db: Session = Depends(get_db),
):
    """Save or clear the lead's tailored first email. Saving is
    validated against the standing draft rules (subject shape,
    no em dash, ≤120 words, no prices); violations come back as
    a notice and nothing is stored. Clearing returns the lead
    to the shared step-1 template."""
    lead = (
        db.query(AcquisitionLead).filter(AcquisitionLead.id == lead_id).first()
    )
    notice = "custom-saved"
    if lead is not None:
        if action == "reset":
            acq.set_custom_step1(db, lead, "", "")
            notice = "custom-reset"
        else:
            errors = acq.set_custom_step1(db, lead, subject, body)
            if errors:
                notice = "custom-error:" + "；".join(errors)
    return RedirectResponse(url=_back_url(back, notice), status_code=303)


@router.post("/acquisition/{lead_id}/send-test")
def lead_send_test(
    lead_id: int, back: str = Form(default=""), db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Pre-flight: send this lead's rendered step-1 mail to the
    current user's own mailbox ([TEST] subject). No OutreachSend
    row, no cap consumption, no sequence state change."""
    lead = (
        db.query(AcquisitionLead).filter(AcquisitionLead.id == lead_id).first()
    )
    notice = "test-sent:" + (user.email or "")
    if lead is not None:
        result = acq.send_test_email(db, lead, user.email or "")
        if not result.get("sent"):
            notice = "test-failed:" + (result.get("error") or "发送失败")
    return RedirectResponse(url=_back_url(back, notice), status_code=303)


@router.post("/acquisition/{lead_id}/fix-email")
def lead_fix_email(
    lead_id: int,
    contact_email: str = Form(default=""),
    back: str = Form(default=""),
    db: Session = Depends(get_db),
):
    """Human fix after a bounce: set a replacement contact email
    and clear the invalid flag. The sequence stays paused; the
    operator resumes it explicitly."""
    lead = (
        db.query(AcquisitionLead).filter(AcquisitionLead.id == lead_id).first()
    )
    notice = "email-fixed"
    email = (contact_email or "").strip().lower()
    if lead is not None:
        if "@" not in email or "." not in email.split("@", 1)[-1]:
            notice = "email-fix-invalid"
        else:
            lead.contact_email = email
            lead.email_invalid = False
            db.add(lead)
            seq = (
                db.query(OutreachSequence)
                .filter(OutreachSequence.lead_id == lead.id)
                .first()
            )
            if seq is not None and seq.pause_reason == "bounce":
                seq.pause_reason = ""
                db.add(seq)
            db.commit()
    return RedirectResponse(url=_back_url(back, notice), status_code=303)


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


# ---------------------------------------------------------------------
# Leads workbench (/acquisition/leads)
# ---------------------------------------------------------------------

def _wb_filters(request: Request) -> dict:
    p = request.query_params
    return {
        "queue": p.get("queue", ""),
        "q": p.get("q", ""),
        "country": p.get("country", ""),
        "batch": p.get("batch", ""),
        "tier": p.get("tier", ""),
        "email_status": p.get("email_status", ""),
        "custom": p.get("custom", ""),
        "wave": p.get("wave", ""),
        "buyer_type": p.get("buyer_type", ""),
        "sort": p.get("sort", "score"),
    }


def _wb_back(request: Request) -> str:
    """Current workbench URL (path + query) for form round-trips."""
    url = request.url.path
    if request.url.query:
        url += "?" + request.url.query
    return url


@router.get("/acquisition/leads")
def leads_workbench(
    request: Request, notice: str = "", detail: int = 0,
    db: Session = Depends(get_db),
):
    from app.routers.common import paginate_list

    acq.ensure_templates(db)
    from app.services import funnel as _funnel

    _funnel.refresh_lead_temperatures(db)
    counts = wb.queue_counts(db)
    filters = _wb_filters(request)
    if filters["queue"] not in wb.QUEUES:
        # Default: exceptions first, else the waiting queue.
        filters["queue"] = (
            "needs_action" if counts["needs_action"] else "waiting"
        )
    rows = wb.list_leads(db, **filters)
    pagination = paginate_list(rows, request)
    detail_row = None
    timeline: list[dict] = []
    detail_draft = None
    if detail:
        detail_row = next(
            (r for r in wb.list_leads(db) if r["lead"].id == detail), None
        )
        if detail_row is not None:
            timeline = wb.lead_timeline(db, detail_row["lead"])
            detail_draft = acq.render_step1(db, detail_row["lead"])
    return templates.TemplateResponse(
        request,
        "acquisition/leads.html",
        page_ctx(
            request,
            "acquisition_leads",
            pagination=pagination,
            counts=counts,
            queue_labels=wb.QUEUE_LABELS,
            filters=filters,
            options=wb.filter_options(db),
            waves=wb.WAVES,
            wave_counts=wb.wave_counts(db),
            buyer_types=["分销商/批发", "小零售商", "进口商", "其他"],
            auto_approved_24h=acq.dashboard_stats(db).get("auto_approved_24h", 0),
            email_status_labels=wb.EMAIL_STATUS_LABELS,
            lead_labels=LeadStatus.LABELS,
            seq_labels={
                SequenceStatus.ACTIVE: "进行中",
                SequenceStatus.PAUSED: "已暂停",
                SequenceStatus.REPLIED: "已回复",
                SequenceStatus.COMPLETED: "已完成",
            },
            outreach_enabled=acq.outreach_enabled(db),
            outreach_daily_cap=acq.outreach_daily_cap(db),
            detail_row=detail_row,
            timeline=timeline,
            detail_draft=detail_draft,
            back=_wb_back(request),
            temp_labels=_funnel.TEMP_LABELS,
            notice=notice,
        ),
    )


@router.post("/acquisition/leads/bulk")
async def leads_bulk(
    request: Request, db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Bulk workbench actions: start / pause / set wave. Start
    reuses the phase-1 path (daily-cap staggering; the outreach
    switch still governs sending)."""
    form = await request.form()
    action = (form.get("action") or "").strip()
    wave = (form.get("wave") or "").strip()
    back = (form.get("back") or "/acquisition/leads").strip()
    ids = []
    for raw in form.getlist("ids"):
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    notice = "bulk-none"
    if action == "start" and not user.is_manager_or_admin:
        raise HTTPException(status_code=403, detail="manager required")
    if action == "start":
        result = wb.bulk_start(db, ids)
        notice = f"bulk-started:{result['started']}:{result['skipped']}"
    elif action == "pause":
        result = wb.bulk_pause(db, ids)
        notice = f"bulk-paused:{result['paused']}:{result['skipped']}"
    elif action == "wave":
        result = wb.set_wave(db, ids, wave)
        notice = f"bulk-wave:{wave}:{result['updated']}"
    return RedirectResponse(url=_back_url(back, notice), status_code=303)


@router.post("/acquisition/leads/{lead_id}/wave")
def lead_set_wave(
    lead_id: int,
    wave: str = Form(default=""),
    back: str = Form(default=""),
    db: Session = Depends(get_db),
):
    result = wb.set_wave(db, [lead_id], wave)
    notice = f"wave-set:{wave}" if result["updated"] else "wave-invalid"
    return RedirectResponse(url=_back_url(back, notice), status_code=303)


@router.get("/acquisition/leads/export.csv")
def leads_export(
    request: Request, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    """CSV export of the selected leads (ids param) or the
    current filtered set. No prices anywhere."""
    from fastapi.responses import Response

    ids_param = request.query_params.get("ids", "")
    ids = []
    for raw in ids_param.split(","):
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    rows = wb.list_leads(db, **_wb_filters(request))
    if ids:
        wanted = set(ids)
        rows = [r for r in rows if r["lead"].id in wanted]
    body = wb.export_csv(rows)
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="gnker-leads.csv"'
        },
    )
