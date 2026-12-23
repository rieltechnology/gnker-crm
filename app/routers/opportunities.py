"""Opportunities — list, kanban board, detail, create, edit (pages + JSON API).

Stages: 询盘 / 已确认 / 报价已发 / 样品已发 / 谈判 / 成交 / 丢单.
"Open" means any stage except 成交 and 丢单.
"""

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Opportunity, Person, Task
from app.models.opportunity import OPPORTUNITY_SOURCES, OpportunityStage
from app.rendering import templates
from app.services.pipeline import (
    create_quote_for_opportunity,
    create_sample_for_opportunity,
)
from app.services.auth import get_current_user
from app.services.permissions import log_audit
from app.routers.common import (
    page_ctx,
    paginate_query,
    parse_date,
    parse_decimal,
    parse_int,
)

router = APIRouter(tags=["opportunities"])

STAGES = list(OpportunityStage)
OPEN_STAGES = [s for s in STAGES if s not in (OpportunityStage.WON, OpportunityStage.LOST)]


def _serialize(o: Opportunity) -> dict:
    return {
        "id": o.id,
        "company_id": o.company_id,
        "person_id": o.person_id,
        "title": o.title,
        "stage": o.stage.value,
        "amount": float(o.amount) if o.amount is not None else None,
        "currency": o.currency,
        "probability": o.probability,
        "source": o.source,
        "expected_close_date": (
            o.expected_close_date.isoformat() if o.expected_close_date else None
        ),
        "notes": o.notes,
        "owner_user_id": o.owner_user_id,
        "created_at": o.created_at.isoformat() if o.created_at else None,
    }


def _validate(amount, probability) -> str:
    """Server-side amount/probability guard; '' when valid."""
    if amount is not None and amount < 0:
        return "商机金额不能为负数"
    if probability is not None and not (0 <= probability <= 100):
        return "成交概率必须在 0–100 之间"
    return ""


def _apply_filters(db: Session, q: str | None, stage: str | None, company_id: int | None):
    query = db.query(Opportunity).filter(Opportunity.deleted_at.is_(None))
    if q:
        like = f"%{q}%"
        query = query.join(Company, Opportunity.company_id == Company.id).filter(
            Opportunity.title.ilike(like) | Company.name.ilike(like)
        )
    if stage:
        try:
            query = query.filter(Opportunity.stage == OpportunityStage(stage))
        except ValueError:
            pass
    if company_id:
        query = query.filter(Opportunity.company_id == company_id)
    return query.order_by(Opportunity.id.desc())


# ---- Pages ----

@router.get("/opportunities")
def list_page(
    request: Request,
    q: str | None = None,
    stage: str | None = None,
    company_id: int | None = None,
    db: Session = Depends(get_db),
):
    pagination = paginate_query(_apply_filters(db, q, stage, company_id), request)
    opportunities = pagination.items
    companies = db.query(Company).order_by(Company.name.asc()).all()
    company_map = {c.id: c.name for c in companies}
    return templates.TemplateResponse(
        request,
        "opportunities/list.html",
        page_ctx(
            request,
            "opportunities",
            opportunities=opportunities,
            pagination=pagination,
            companies=companies,
            company_map=company_map,
            stages=STAGES,
            q=q or "",
            stage=stage or "",
            company_id=company_id or "",
        ),
    )


@router.get("/opportunities/board")
def board_page(request: Request, db: Session = Depends(get_db)):
    # Read-only: stuck-task upkeep runs from the dashboard (manager/
    # admin) and the daily workflow, never from a board GET — a
    # sales/readonly view must not write or retire others' tasks.
    opportunities = (
        db.query(Opportunity)
        .filter(Opportunity.deleted_at.is_(None))
        .order_by(Opportunity.id.desc())
        .all()
    )
    companies = db.query(Company).order_by(Company.name.asc()).all()
    company_map = {c.id: c.name for c in companies}
    columns = {stage: [] for stage in STAGES}
    for opp in opportunities:
        columns[opp.stage].append(opp)
    return templates.TemplateResponse(
        request,
        "opportunities/board.html",
        page_ctx(
            request,
            "opportunities",
            columns=columns,
            stages=STAGES,
            company_map=company_map,
        ),
    )


@router.get("/opportunities/new")
def new_page(
    request: Request,
    company_id: int | None = None,
    db: Session = Depends(get_db),
):
    companies = db.query(Company).order_by(Company.name.asc()).all()
    people = db.query(Person).order_by(Person.name.asc()).all()
    return templates.TemplateResponse(
        request,
        "opportunities/form.html",
        page_ctx(
            request,
            "opportunities",
            opportunity=None,
            companies=companies,
            people=people,
            stages=STAGES,
            sources=OPPORTUNITY_SOURCES,
            preselect_company=company_id or "",
            error="",
        ),
    )


@router.post("/opportunities/new")
def create_page(
    request: Request,
    company_id: int = Form(...),
    title: str = Form(...),
    person_id: str = Form(""),
    stage: str = Form(OpportunityStage.INQUIRY.value),
    amount: str = Form(""),
    currency: str = Form("USD"),
    probability: str = Form(""),
    expected_close_date: str = Form(""),
    source: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        stage_value = OpportunityStage(stage)
    except ValueError:
        stage_value = OpportunityStage.INQUIRY
    prob = parse_int(probability, 0)
    prob = 0 if prob is None else prob
    err = _validate(parse_decimal(amount), prob)
    if err:
        companies = db.query(Company).order_by(Company.name.asc()).all()
        people = db.query(Person).order_by(Person.name.asc()).all()
        return templates.TemplateResponse(
            request, "opportunities/form.html",
            page_ctx(request, "opportunities", opportunity=None,
                     companies=companies, people=people, stages=STAGES,
                     sources=OPPORTUNITY_SOURCES,
                     preselect_company=company_id, error=err),
            status_code=400,
        )
    opp = Opportunity(
        company_id=company_id,
        person_id=parse_int(person_id),
        title=title.strip(),
        stage=stage_value,
        amount=parse_decimal(amount),
        currency=(currency or "USD").strip().upper()[:3],
        probability=prob,
        expected_close_date=parse_date(expected_close_date),
        source=source.strip()[:50],
        notes=notes.strip(),
        owner_user_id=current_user.id,
    )
    db.add(opp)
    db.commit()
    return RedirectResponse(url=f"/opportunities/{opp.id}", status_code=303)


@router.get("/opportunities/{opp_id}")
def detail_page(request: Request, opp_id: int, db: Session = Depends(get_db)):
    opp = db.get(Opportunity, opp_id)
    if opp is None or opp.deleted_at:
        return RedirectResponse(url="/opportunities", status_code=303)
    company = db.get(Company, opp.company_id)
    person = db.get(Person, opp.person_id) if opp.person_id else None
    tasks = (
        db.query(Task)
        .filter(Task.related_type == "opportunity", Task.related_id == opp_id)
        .order_by(Task.id.desc())
        .all()
    )
    return templates.TemplateResponse(
        request,
        "opportunities/detail.html",
        page_ctx(
            request,
            "opportunities",
            opportunity=opp,
            company=company,
            person=person,
            tasks=tasks,
            stages=STAGES,
        ),
    )


@router.get("/opportunities/{opp_id}/edit")
def edit_page(request: Request, opp_id: int, db: Session = Depends(get_db)):
    opp = db.get(Opportunity, opp_id)
    if opp is None or opp.deleted_at:
        return RedirectResponse(url="/opportunities", status_code=303)
    companies = db.query(Company).order_by(Company.name.asc()).all()
    people = db.query(Person).order_by(Person.name.asc()).all()
    return templates.TemplateResponse(
        request,
        "opportunities/form.html",
        page_ctx(
            request,
            "opportunities",
            opportunity=opp,
            companies=companies,
            people=people,
            stages=STAGES,
            sources=OPPORTUNITY_SOURCES,
            preselect_company=opp.company_id,
            error="",
        ),
    )


@router.post("/opportunities/{opp_id}/edit")
def update_page(
    request: Request,
    opp_id: int,
    company_id: int = Form(...),
    title: str = Form(...),
    person_id: str = Form(""),
    stage: str = Form(...),
    amount: str = Form(""),
    currency: str = Form("USD"),
    probability: str = Form(""),
    expected_close_date: str = Form(""),
    source: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    opp = db.get(Opportunity, opp_id)
    if opp is None or opp.deleted_at:
        return RedirectResponse(url="/opportunities", status_code=303)
    try:
        stage_value = OpportunityStage(stage)
    except ValueError:
        stage_value = opp.stage
    prob = parse_int(probability, 0)
    prob = 0 if prob is None else prob
    err = _validate(parse_decimal(amount), prob)
    if err:
        companies = db.query(Company).order_by(Company.name.asc()).all()
        people = db.query(Person).order_by(Person.name.asc()).all()
        return templates.TemplateResponse(
            request, "opportunities/form.html",
            page_ctx(request, "opportunities", opportunity=opp,
                     companies=companies, people=people, stages=STAGES,
                     sources=OPPORTUNITY_SOURCES,
                     preselect_company=opp.company_id, error=err),
            status_code=400,
        )
    opp.company_id = company_id
    opp.person_id = parse_int(person_id)
    opp.title = title.strip()
    opp.stage = stage_value
    opp.amount = parse_decimal(amount)
    opp.currency = (currency or "USD").strip().upper()[:3]
    opp.probability = prob
    opp.expected_close_date = parse_date(expected_close_date)
    opp.source = source.strip()[:50]
    opp.notes = notes.strip()
    db.commit()
    return RedirectResponse(url=f"/opportunities/{opp.id}", status_code=303)


@router.post("/opportunities/{opp_id}/delete")
def delete_page(opp_id: int, db: Session = Depends(get_db),
                current_user=Depends(get_current_user)):
    from datetime import datetime

    opp = db.get(Opportunity, opp_id)
    if opp is not None and not opp.deleted_at:
        opp.deleted_at = datetime.utcnow()
        db.commit()
        log_audit(db, current_user, "delete", "opportunity", opp.id, opp.title)
    return RedirectResponse(url="/opportunities", status_code=303)


@router.post("/opportunities/{opp_id}/stage")
def move_stage_page(
    opp_id: int,
    stage: str = Form(...),
    format: str = Form(""),
    db: Session = Depends(get_db),
):
    """Move a stage from the board (drag-and-drop, format=json) or the
    detail page (plain form post, redirects back to the detail page)."""
    opp = db.get(Opportunity, opp_id)
    if opp is None:
        if format == "json":
            return JSONResponse({"error": "not found"}, status_code=404)
        return RedirectResponse(url="/opportunities", status_code=303)
    try:
        opp.stage = OpportunityStage(stage)
    except ValueError:
        if format == "json":
            return JSONResponse({"error": "invalid stage"}, status_code=400)
        return RedirectResponse(url=f"/opportunities/{opp_id}", status_code=303)
    db.commit()
    if format == "json":
        return JSONResponse({"ok": True, "stage": opp.stage.value})
    return RedirectResponse(url=f"/opportunities/{opp_id}", status_code=303)


@router.post("/opportunities/{opp_id}/quote")
def one_click_quote_page(opp_id: int, db: Session = Depends(get_db),
                         current_user=Depends(get_current_user)):
    """一键生成报价：create a quote prefilled from the opportunity,
    advance the stage to 报价已发 when still before it, and land on
    the quote edit page to fill in lines and prices."""
    opp = db.get(Opportunity, opp_id)
    if opp is None:
        return RedirectResponse(url="/opportunities", status_code=303)
    quote = create_quote_for_opportunity(db, opp, creator_id=current_user.id)
    return RedirectResponse(url=f"/quotes/{quote.id}/edit", status_code=303)


@router.post("/opportunities/{opp_id}/sample")
def one_click_sample_page(opp_id: int, db: Session = Depends(get_db),
                          current_user=Depends(get_current_user)):
    """一键生成样品：create a sample linked to the opportunity,
    advance the stage to 样品已发 when still before it, and land on
    the sample edit page to fill in product and tracking."""
    opp = db.get(Opportunity, opp_id)
    if opp is None:
        return RedirectResponse(url="/opportunities", status_code=303)
    sample = create_sample_for_opportunity(db, opp, creator_id=current_user.id)
    return RedirectResponse(url=f"/samples/{sample.id}/edit", status_code=303)


# ---- JSON API ----

@router.get("/api/opportunities")
def api_list(
    q: str | None = None,
    stage: str | None = None,
    company_id: int | None = None,
    db: Session = Depends(get_db),
):
    return [_serialize(o) for o in _apply_filters(db, q, stage, company_id).all()]


@router.get("/api/opportunities/{opp_id}")
def api_get(opp_id: int, db: Session = Depends(get_db)):
    opp = db.get(Opportunity, opp_id)
    if opp is None or opp.deleted_at:
        raise HTTPException(status_code=404, detail="not found")
    return _serialize(opp)


@router.post("/api/opportunities", status_code=201)
def api_create(payload: dict, db: Session = Depends(get_db),
               current_user=Depends(get_current_user)):
    if not (payload.get("title") or "").strip():
        raise HTTPException(status_code=400, detail="title is required")
    if not parse_int(payload.get("company_id")):
        raise HTTPException(status_code=400, detail="company_id is required")
    stage_value = OpportunityStage.INQUIRY
    if payload.get("stage"):
        try:
            stage_value = OpportunityStage(payload["stage"])
        except ValueError:
            pass
    prob = parse_int(payload.get("probability"), 0)
    prob = 0 if prob is None else prob
    err = _validate(parse_decimal(payload.get("amount")), prob)
    if err:
        raise HTTPException(status_code=400, detail=err)
    opp = Opportunity(
        company_id=int(payload["company_id"]),
        person_id=parse_int(payload.get("person_id")),
        title=payload["title"].strip(),
        stage=stage_value,
        amount=parse_decimal(payload.get("amount")),
        currency=(payload.get("currency") or "USD").strip().upper()[:3],
        probability=prob,
        expected_close_date=parse_date(payload.get("expected_close_date")),
        source=(payload.get("source") or "").strip()[:50],
        notes=(payload.get("notes") or "").strip(),
        owner_user_id=current_user.id,
    )
    db.add(opp)
    db.commit()
    db.refresh(opp)
    return _serialize(opp)


@router.put("/api/opportunities/{opp_id}")
def api_update(opp_id: int, payload: dict, db: Session = Depends(get_db)):
    opp = db.get(Opportunity, opp_id)
    if opp is None or opp.deleted_at:
        raise HTTPException(status_code=404, detail="not found")
    if "amount" in payload or "probability" in payload:
        prob = parse_int(payload.get("probability"), opp.probability)
        prob = opp.probability if prob is None else prob
        amt = (parse_decimal(payload.get("amount"))
               if "amount" in payload else opp.amount)
        err = _validate(amt, prob)
        if err:
            raise HTTPException(status_code=400, detail=err)
    if "company_id" in payload and parse_int(payload.get("company_id")):
        opp.company_id = int(payload["company_id"])
    if "person_id" in payload:
        opp.person_id = parse_int(payload.get("person_id"))
    if "title" in payload:
        opp.title = (payload["title"] or "").strip()
    if "stage" in payload:
        try:
            opp.stage = OpportunityStage(payload["stage"])
        except ValueError:
            pass
    if "amount" in payload:
        opp.amount = parse_decimal(payload.get("amount"))
    if "currency" in payload:
        opp.currency = (payload["currency"] or "USD").strip().upper()[:3]
    if "probability" in payload:
        prob = parse_int(payload.get("probability"), 0)
        opp.probability = 0 if prob is None else prob
    if "expected_close_date" in payload:
        opp.expected_close_date = parse_date(payload.get("expected_close_date"))
    if "source" in payload:
        opp.source = (payload["source"] or "").strip()[:50]
    if "notes" in payload:
        opp.notes = (payload["notes"] or "").strip()
    db.commit()
    return _serialize(opp)


@router.delete("/api/opportunities/{opp_id}")
def api_delete(opp_id: int, db: Session = Depends(get_db),
               current_user=Depends(get_current_user)):
    from datetime import datetime

    opp = db.get(Opportunity, opp_id)
    if opp is None or opp.deleted_at:
        raise HTTPException(status_code=404, detail="not found")
    opp.deleted_at = datetime.utcnow()
    db.commit()
    log_audit(db, current_user, "delete", "opportunity", opp.id, opp.title)
    return {"deleted": opp_id}
