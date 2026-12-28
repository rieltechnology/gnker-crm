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


def _opp_timeline(db, opp, page):
    from app.services.timeline import opportunity_timeline

    return opportunity_timeline(db, opp, page=page)

def _funnel_opp(db, opp):
    from app.services import funnel

    for q in opp.quotes:
        funnel.ensure_quote_view_token(db, q)
    return {
        "predicted": funnel.predicted_probability(db, opp),
        "lost_reasons": funnel.LOST_REASONS,
        "sla_hours": round(
            (__import__("datetime").datetime.utcnow() - opp.created_at)
            .total_seconds() / 3600, 1) if opp.created_at else None,
    }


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
def board_page(
    request: Request,
    q: str | None = None,
    owner: str | None = None,
    stage: str | None = None,
    sort: str = "new",
    expand: str | None = None,
    db: Session = Depends(get_db),
):
    # Read-only: stuck-task upkeep runs from the dashboard (manager/
    # admin) and the daily workflow, never from a board GET — a
    # sales/readonly view must not write or retire others' tasks.
    from datetime import datetime

    from app.models import CustomerTag, User
    from app.models.task import TaskStatus
    from app.services import funnel

    query = db.query(Opportunity).filter(Opportunity.deleted_at.is_(None))
    if q:
        like = f"%{q}%"
        query = query.join(Company, Opportunity.company_id == Company.id).filter(
            Opportunity.title.ilike(like) | Company.name.ilike(like)
        )
    if owner == "pool":
        query = query.filter(Opportunity.owner_user_id.is_(None))
    elif owner and owner.isdigit():
        query = query.filter(Opportunity.owner_user_id == int(owner))
    opportunities = query.order_by(Opportunity.id.desc()).all()

    companies = {c.id: c for c in db.query(Company).all()}
    people = {p.id: p for p in db.query(Person).all()}
    users = {u.id: u for u in db.query(User).all()}
    tags: dict[int, list[str]] = {}
    for t in db.query(CustomerTag).filter(
        CustomerTag.company_id.isnot(None)).all():
        tags.setdefault(t.company_id, []).append(t.name)
    next_tasks: dict[int, Task] = {}
    for t in (
        db.query(Task)
        .filter(Task.related_type == "opportunity",
                Task.status == TaskStatus.OPEN)
        .order_by(Task.due_date.asc().nullslast(), Task.id.asc())
        .all()
    ):
        if t.related_id and t.related_id not in next_tasks:
            next_tasks[t.related_id] = t

    now = datetime.utcnow()
    cards: dict[int, dict] = {}
    for o in opportunities:
        changed = o.stage_changed_at or o.updated_at or o.created_at
        days = max(0, (now - changed).days) if changed else 0
        owner_user = users.get(o.owner_user_id)
        owner_name = (
            (owner_user.display_name or owner_user.email.split("@")[0])
            if owner_user else ""
        )
        task = next_tasks.get(o.id)
        cards[o.id] = {
            "opp": o,
            "company": companies.get(o.company_id),
            "person": people.get(o.person_id) if o.person_id else None,
            "owner_name": owner_name,
            "owner_initial": (owner_name[:1] or "?").upper(),
            "days_in_stage": days,
            "stale": ("red" if days >= 14 else "amber" if days >= 7 else ""),
            "probability": o.probability or funnel.predicted_probability(db, o),
            "predicted": not o.probability,
            "next_task": task,
            "tags": tags.get(o.company_id, [])[:3],
            "last_activity": o.updated_at or o.created_at,
        }

    def sort_key(card):
        o = card["opp"]
        if sort == "amount":
            return (-(float(o.amount) if o.amount is not None else -1), -o.id)
        if sort == "stale":
            return (-card["days_in_stage"], -o.id)
        return (-o.id,)

    visible = STAGES
    if stage:
        try:
            visible = [OpportunityStage(stage)]
        except ValueError:
            visible = STAGES
    counts_all = {s: 0 for s in STAGES}
    for o in opportunities:
        counts_all[o.stage] += 1
    board_columns = []
    for idx, s in enumerate(STAGES):
        if s not in visible:
            continue
        col_cards = sorted(
            (cards[o.id] for o in opportunities if o.stage == s), key=sort_key)
        totals: dict[str, float] = {}
        for c in col_cards:
            if c["opp"].amount is not None:
                cur = c["opp"].currency or "USD"
                totals[cur] = totals.get(cur, 0) + float(c["opp"].amount)
        nxt = STAGES[idx + 1] if idx + 1 < len(STAGES) else None
        hint = ""
        if nxt and counts_all[s]:
            hint = f"→{nxt.value} {counts_all[nxt]}"
        # 数据诚实（第3批）：列内默认只渲染 20 张，列头计数与金额
        # 合计仍是全列口径；expand=<阶段> 展开该列全部，其余列不变。
        expanded = expand == s.value
        shown = col_cards if expanded else col_cards[:20]
        board_columns.append({
            "stage": s, "cards": shown, "count": len(col_cards),
            "shown": len(shown), "hidden": len(col_cards) - len(shown),
            "expanded": expanded,
            "totals": sorted(totals.items()), "hint": hint,
        })
    owners = [
        {"id": u.id, "name": u.display_name or u.email}
        for u in sorted(users.values(), key=lambda u: u.id)
    ]
    return templates.TemplateResponse(
        request,
        "opportunities/board.html",
        page_ctx(
            request,
            "opportunities",
            board_columns=board_columns,
            stages=STAGES,
            owners=owners,
            q=q or "",
            owner=owner or "",
            stage=stage or "",
            sort=sort if sort in ("new", "amount", "stale") else "new",
            expand=expand or "",
            lost_reasons=funnel.LOST_REASONS,
        ),
    )


@router.get("/opportunities/new")
def new_page(
    request: Request,
    company_id: int | None = None,
    person_id: int | None = None,
    source: str = "",
    title: str = "",
    notes: str = "",
    db: Session = Depends(get_db),
):
    # Prefill from the profile rail / company page (batch2): the new
    # deal starts attached to the customer the operator is looking
    # at. Unknown ids are ignored, never error the form.
    person = db.get(Person, person_id) if person_id else None
    if company_id and db.get(Company, company_id) is None:
        company_id = None
    if company_id is None and person is not None:
        company_id = person.company_id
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
            preselect_person=person.id if person else "",
            preselect_source=source.strip()[:50],
            prefill_title=title.strip()[:255],
            prefill_notes=notes.strip()[:1000],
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
def detail_page(request: Request, opp_id: int, tl_page: int = 1,
                db: Session = Depends(get_db)):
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
            funnel_opp=_funnel_opp(db, opp),
            timeline=_opp_timeline(db, opp, tl_page),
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
    lost_reason: str = Form(""),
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
    from app.services import funnel as _funnel

    old_stage = opp.stage
    if _funnel.record_stage_change(opp, stage_value, lost_reason):
        db.rollback()
        return RedirectResponse(
            url=f"/opportunities/{opp.id}?error=lost-reason",
            status_code=303)
    opp.company_id = company_id
    opp.person_id = parse_int(person_id)
    opp.title = title.strip()
    opp.amount = parse_decimal(amount)
    opp.currency = (currency or "USD").strip().upper()[:3]
    opp.probability = prob
    opp.expected_close_date = parse_date(expected_close_date)
    opp.source = source.strip()[:50]
    opp.notes = notes.strip()
    db.commit()
    if old_stage != stage_value:
        log_audit(db, getattr(request.state, "user", None),
                  "stage_change", "opportunity", opp.id,
                  f"{old_stage.value} → {stage_value.value}"
                  + (f"（{opp.lost_reason}）" if opp.lost_reason else ""))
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
    request: Request,
    opp_id: int,
    stage: str = Form(...),
    format: str = Form(""),
    lost_reason: str = Form(""),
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
        new_stage = OpportunityStage(stage)
    except ValueError:
        if format == "json":
            return JSONResponse({"error": "invalid stage"}, status_code=400)
        return RedirectResponse(url=f"/opportunities/{opp_id}", status_code=303)
    from app.services import funnel as _funnel

    old_stage = opp.stage
    err = _funnel.record_stage_change(opp, new_stage, lost_reason)
    if err:
        db.rollback()
        if format == "json":
            return JSONResponse(
                {"error": err, "need_lost_reason": True}, status_code=400)
        return RedirectResponse(
            url=f"/opportunities/{opp_id}?error=lost-reason",
            status_code=303)
    db.commit()
    if old_stage != new_stage:
        # Stage history for the deal timeline (batch4).
        log_audit(db, getattr(request.state, "user", None), "stage_change", "opportunity", opp.id,
                  f"{old_stage.value} → {new_stage.value}"
                  + (f"（{opp.lost_reason}）" if opp.lost_reason else ""))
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


@router.post("/opportunities/{opp_id}/sample-to-bulk")
def sample_to_bulk_page(opp_id: int, db: Session = Depends(get_db),
                        current_user=Depends(get_current_user)):
    """样品转批量单：one-click bulk quote from a sampled deal."""
    opp = db.get(Opportunity, opp_id)
    if opp is None:
        return RedirectResponse(url="/opportunities", status_code=303)
    quote = create_quote_for_opportunity(db, opp, creator_id=current_user.id)
    if opp.samples:
        sample = opp.samples[-1]
        quote.notes = (quote.notes or "") + (
            f"\n批量单（样品 {sample.product_name} 转）")
        db.add(quote)
        db.commit()
    return RedirectResponse(url=f"/quotes/{quote.id}/edit", status_code=303)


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
            from app.services import funnel as _funnel

            err = _funnel.record_stage_change(
                opp, OpportunityStage(payload["stage"]),
                str(payload.get("lost_reason") or ""))
            if err:
                db.rollback()
                raise HTTPException(status_code=400, detail=err)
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
