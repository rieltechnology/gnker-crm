"""Batch B/C pages: AI draft guard settings + customer segments."""

import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.models.engagement import AiDraftLog, Segment
from app.models.opportunity import OpportunityStage
from app.rendering import templates
from app.routers.common import page_ctx, paginate_list, paginate_query
from app.services import ai_draft_guard, segments as segments_service
from app.services.auth import get_admin_user, get_current_user

router = APIRouter(tags=["engagement"])


@router.get("/settings/ai-draft")
def ai_draft_settings_page(
    request: Request,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    pagination = paginate_query(
        db.query(AiDraftLog).order_by(AiDraftLog.id.desc()), request)
    logs = pagination.items
    return templates.TemplateResponse(
        request,
        "settings/ai_draft.html",
        page_ctx(
            request, "ai_draft_settings",
            categories=[
                (key, label)
                for key, (label, _default)
                in ai_draft_guard.BLOCKLIST_CATEGORIES.items()
            ],
            blocklist=ai_draft_guard.get_blocklist(db),
            threshold=ai_draft_guard.similarity_threshold(db),
            logs=logs,
            pagination=pagination,
        ),
    )


@router.post("/settings/ai-draft")
async def ai_draft_settings_save(
    request: Request,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    form = await request.form()
    values = {
        category: str(form.get(f"blocklist_{category}") or "")
        for category in ai_draft_guard.BLOCKLIST_CATEGORIES
    }
    try:
        threshold = float(form.get("threshold") or 0.05)
    except ValueError:
        threshold = ai_draft_guard.DEFAULT_THRESHOLD
    ai_draft_guard.save_blocklist(db, values, threshold)
    return RedirectResponse(url="/settings/ai-draft", status_code=303)


@router.get("/segments")
def segments_page(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    pagination = paginate_list(
        db.query(Segment).order_by(Segment.id.desc()).all(), request)
    rows = []
    for segment in pagination.items:
        filters = segments_service.segment_filters(segment)
        rows.append({
            "segment": segment,
            "describe": segments_service.describe(filters),
            "count": len(segments_service.resolve_companies(db, filters)),
        })
    return templates.TemplateResponse(
        request,
        "segments.html",
        page_ctx(
            request, "segments",
            rows=rows,
            pagination=pagination,
            stages=[s.value for s in OpportunityStage],
            channels=list(segments_service.CHANNEL_LABELS.items()),
        ),
    )


@router.post("/segments")
def segments_create(
    name: str = Form(""),
    country: str = Form(""),
    stage: str = Form(""),
    tag: str = Form(""),
    last_contact_days: str = Form(""),
    channel: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    name = (name or "").strip()[:120]
    if name:
        filters = segments_service.parse_filters({
            "country": country, "stage": stage, "tag": tag,
            "last_contact_days": last_contact_days, "channel": channel,
        })
        db.add(Segment(
            name=name,
            filters_json=json.dumps(filters, ensure_ascii=False),
            created_by=getattr(user, "id", None),
        ))
        db.commit()
    return RedirectResponse(url="/segments", status_code=303)


@router.post("/segments/{segment_id}/delete")
def segments_delete(
    segment_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    segment = db.get(Segment, segment_id)
    if segment is not None:
        # Only the creator (or a manager/admin) may delete a segment;
        # legacy rows without a creator are manager-only.
        if not user.is_manager_or_admin and segment.created_by != user.id:
            raise HTTPException(status_code=403, detail="只能删除自己创建的分群")
        db.delete(segment)
        db.commit()
    return RedirectResponse(url="/segments", status_code=303)
