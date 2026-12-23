"""Workbench extreme pack (2026-12-19): today action centre, rule-based
company scoring, duplicate detection, company tags and sales insights.

Benchmarked against HubSpot prospecting workspace / lead scoring,
Pipedrive activity-based selling + rotting deals, Apollo lead scoring
and OKKI （小满） follow-up reminders. Everything here is read-only
except (a) one-click follow-up task generation, which only creates
Task rows, and (b) company tags stored as JSON in app_settings.
No mail is sent, no buyer is contacted, no record is merged or
deleted.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

from sqlalchemy.orm import Session, selectinload

from app.models import (
    Company,
    Message,
    Note,
    Opportunity,
    Person,
    Quote,
    Sample,
    Task,
    WebChatConversation,
    WhatsappMessage,
)
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus
from app.services import app_settings

TAGS_KEY = "workbench_company_tags"
OPEN_STAGES = [
    s for s in OpportunityStage
    if s not in (OpportunityStage.WON, OpportunityStage.LOST)
]
# Rotting thresholds per stage (days without update), Pipedrive-style.
ROTTING_DAYS = {
    OpportunityStage.INQUIRY: 3,
    OpportunityStage.CONFIRMED: 5,
    OpportunityStage.QUOTE_SENT: 7,
    OpportunityStage.SAMPLE_SENT: 10,
    OpportunityStage.NEGOTIATION: 7,
}


# ---------------------------------------------------------------- tags
def get_tags(db: Session) -> dict[str, list[str]]:
    raw = app_settings.get_json_setting(db, TAGS_KEY)
    if isinstance(raw, dict):
        return {
            str(k): [str(t) for t in v if str(t).strip()]
            for k, v in raw.items() if isinstance(v, list)
        }
    return {}


def set_company_tags(db: Session, company_id: int, tags: list[str]) -> list[str]:
    clean: list[str] = []
    for tag in tags:
        tag = tag.strip()[:40]
        if tag and tag not in clean:
            clean.append(tag)
    all_tags = get_tags(db)
    if clean:
        all_tags[str(company_id)] = clean
    else:
        all_tags.pop(str(company_id), None)
    app_settings.set_setting(db, TAGS_KEY, json.dumps(all_tags, ensure_ascii=False))
    db.commit()
    return clean


def tag_cloud(db: Session) -> list[tuple[str, int]]:
    counter: Counter[str] = Counter()
    for tags in get_tags(db).values():
        counter.update(tags)
    return counter.most_common()


# ------------------------------------------------------------- scoring
def score_company(db: Session, company: Company, now: datetime | None = None) -> dict:
    """Transparent rule score 0-100 with reasons (Apollo/HubSpot style,
    but every point is explainable; no black-box AI)."""
    now = now or datetime.utcnow()
    score = 0
    reasons: list[str] = []

    def add(points: int, reason: str) -> None:
        nonlocal score
        score += points
        reasons.append(f"+{points} {reason}")

    if company.website:
        add(10, "有官网")
    if company.country:
        add(5, "有国家")
    if company.type:
        add(5, "有客户类型")
    if company.source:
        add(5, "有来源记录")
    people = company.people or []
    if people:
        add(10, f"{len(people)} 位联系人")
    if any(p.email for p in people):
        add(10, "联系人有邮箱")
    if any(p.title for p in people):
        add(5, "联系人有职位")
    opps = company.opportunities or []
    open_opps = [o for o in opps if o.stage in OPEN_STAGES]
    if open_opps:
        add(15, f"{len(open_opps)} 个进行中商机")
    if any(o.stage == OpportunityStage.WON for o in opps):
        add(15, "有成交记录")
    advanced = [
        o for o in open_opps
        if o.stage in (OpportunityStage.QUOTE_SENT,
                       OpportunityStage.SAMPLE_SENT,
                       OpportunityStage.NEGOTIATION)
    ]
    if advanced:
        add(10, "商机已到报价/样品/谈判阶段")
    last_touch = max(
        [company.updated_at or company.created_at]
        + [o.updated_at for o in opps if o.updated_at],
        default=None,
    )
    if last_touch:
        days = (now - last_touch).days
        if days <= 7:
            add(10, "7 天内有互动")
        elif days <= 30:
            add(5, "30 天内有互动")
    return {"score": min(score, 100), "reasons": reasons}


def ranked_companies(db: Session, limit: int = 50) -> list[dict]:
    tags = get_tags(db)
    rows = []
    companies = (
        db.query(Company)
        .options(selectinload(Company.people), selectinload(Company.opportunities))
        .all()
    )
    for company in companies:
        result = score_company(db, company)
        rows.append({
            "company": company,
            "score": result["score"],
            "reasons": result["reasons"],
            "tags": tags.get(str(company.id), []),
        })
    rows.sort(key=lambda r: (-r["score"], r["company"].name.lower()))
    return rows[:limit]


# ----------------------------------------------------------- duplicates
def _domain(website: str) -> str:
    website = (website or "").strip().lower()
    if not website:
        return ""
    if "://" not in website:
        website = "https://" + website
    host = urlparse(website).netloc
    return host[4:] if host.startswith("www.") else host


def _norm_name(name: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", (name or "").lower())


def find_duplicates(db: Session) -> dict:
    """Read-only duplicate candidates: same website domain, same
    normalised name, or contacts sharing one email. Never merges."""
    companies = db.query(Company).all()
    by_domain: dict[str, list[Company]] = defaultdict(list)
    by_name: dict[str, list[Company]] = defaultdict(list)
    for company in companies:
        domain = _domain(company.website)
        if domain:
            by_domain[domain].append(company)
        norm = _norm_name(company.name)
        if norm:
            by_name[norm].append(company)
    by_email: dict[str, list[Person]] = defaultdict(list)
    for person in db.query(Person).filter(Person.email != "").all():
        by_email[person.email.strip().lower()].append(person)
    return {
        "same_domain": [
            {"key": k, "companies": v}
            for k, v in sorted(by_domain.items()) if len(v) > 1
        ],
        "same_name": [
            {"key": k, "companies": v}
            for k, v in sorted(by_name.items()) if len(v) > 1
        ],
        "same_email": [
            {"key": k, "people": v}
            for k, v in sorted(by_email.items()) if len(v) > 1
        ],
    }


# --------------------------------------------------------- today centre
def rotting_opportunities(db: Session, now: datetime | None = None) -> list[dict]:
    now = now or datetime.utcnow()
    rows = []
    for opp in (
        db.query(Opportunity)
        .filter(Opportunity.stage.in_(OPEN_STAGES))
        .all()
    ):
        threshold = ROTTING_DAYS.get(opp.stage, 7)
        updated = opp.updated_at or opp.created_at
        days = (now - updated).days if updated else threshold
        if days >= threshold:
            rows.append({
                "opportunity": opp, "days": days, "threshold": threshold,
            })
    rows.sort(key=lambda r: -r["days"])
    return rows


def today_overview(db: Session, today: date | None = None) -> dict:
    today = today or date.today()
    open_tasks = (
        db.query(Task)
        .filter(Task.status == TaskStatus.OPEN)
        .order_by(Task.due_date.asc().nullslast(), Task.id.asc())
        .all()
    )
    overdue = [t for t in open_tasks if t.due_date and t.due_date < today]
    due_today = [t for t in open_tasks if t.due_date == today]
    upcoming = [
        t for t in open_tasks
        if t.due_date and today < t.due_date <= today + timedelta(days=7)
    ]
    expiring_quotes = [
        q for q in db.query(Quote).all()
        if q.valid_until
        and today <= q.valid_until <= today + timedelta(days=7)
    ]
    expiring_quotes.sort(key=lambda q: q.valid_until)
    sample_followups = [
        s for s in db.query(Sample).all()
        if s.delivered_date and not (s.feedback or "").strip()
        and s.delivered_date <= today - timedelta(days=3)
    ]
    return {
        "today": today,
        "overdue_tasks": overdue,
        "due_today_tasks": due_today,
        "upcoming_tasks": upcoming,
        "rotting": rotting_opportunities(db),
        "expiring_quotes": expiring_quotes,
        "sample_followups": sample_followups,
        "top_companies": ranked_companies(db, limit=5),
        "tag_cloud": tag_cloud(db),
    }


CADENCE_MARKER = "[workbench:cadence]"


def generate_cadence_tasks(
    db: Session, today: date | None = None, owner_user_id: int | None = None
) -> dict:
    """One-click follow-up tasks for rotting deals, expiring quotes
    and delivered samples without feedback. Idempotent: an existing
    open cadence task for the same record blocks a duplicate.
    Creates Task rows only — sends nothing to anyone."""
    today = today or date.today()
    existing = {
        (t.related_type, t.related_id)
        for t in db.query(Task).filter(Task.status == TaskStatus.OPEN).all()
        if CADENCE_MARKER in (t.notes or "")
    }
    created = 0

    def add(title: str, related_type: str, related_id: int, due: date,
            record_owner_id: int | None = None) -> None:
        nonlocal created
        if (related_type, related_id) in existing:
            return
        db.add(Task(
            title=title, status=TaskStatus.OPEN, due_date=due,
            related_type=related_type, related_id=related_id,
            # Task owner: the record's owner when there is one (so
            # the salesperson who owns the deal sees it), else the
            # manager/admin who generated the cadence.
            owner_user_id=record_owner_id or owner_user_id,
            notes=CADENCE_MARKER,
        ))
        existing.add((related_type, related_id))
        created += 1

    for row in rotting_opportunities(db):
        opp = row["opportunity"]
        add(
            f"跟进商机「{opp.title}」（{opp.stage.value}，{row['days']} 天未更新）",
            "opportunity", opp.id, today,
            record_owner_id=getattr(opp, "owner_user_id", None),
        )
    for quote in db.query(Quote).all():
        if quote.valid_until and today <= quote.valid_until <= today + timedelta(days=7):
            add(
                f"报价 {quote.quote_number} 有效期至 {quote.valid_until}，确认客户意向",
                "quote", quote.id, today,
                record_owner_id=getattr(quote, "owner_user_id", None),
            )
    for sample in db.query(Sample).all():
        if (
            sample.delivered_date and not (sample.feedback or "").strip()
            and sample.delivered_date <= today - timedelta(days=3)
        ):
            add(
                f"样品「{sample.product_name}」已送达，询问客户反馈",
                "sample", sample.id, today,
                record_owner_id=getattr(sample, "owner_user_id", None),
            )
    db.commit()
    return {"created": created}


# -------------------------------------------------------------- insights
def insights(db: Session, now: datetime | None = None) -> dict:
    now = now or datetime.utcnow()
    opps = db.query(Opportunity).all()
    won = [o for o in opps if o.stage == OpportunityStage.WON]
    lost = [o for o in opps if o.stage == OpportunityStage.LOST]
    win_rate = (
        round(len(won) / (len(won) + len(lost)) * 100, 1)
        if (len(won) + len(lost)) else None
    )
    cycle_days = [
        (o.updated_at - o.created_at).days
        for o in won if o.created_at and o.updated_at
    ]
    avg_cycle = (
        round(sum(cycle_days) / len(cycle_days), 1) if cycle_days else None
    )
    companies = db.query(Company).all()
    by_source = Counter(c.source or "未记录" for c in companies).most_common()
    by_country = Counter(c.country or "未记录" for c in companies).most_common(10)
    by_type = Counter(c.type or "未记录" for c in companies).most_common()
    stage_counts = [
        (stage.value, sum(1 for o in opps if o.stage == stage))
        for stage in OpportunityStage
    ]
    since = now - timedelta(days=30)
    activity = {
        "邮件": db.query(Message).filter(Message.created_at >= since).count()
        if hasattr(Message, "created_at") else 0,
        "网站聊天会话": db.query(WebChatConversation)
        .filter(WebChatConversation.created_at >= since).count(),
        "WhatsApp 消息": db.query(WhatsappMessage)
        .filter(WhatsappMessage.created_at >= since).count()
        if hasattr(WhatsappMessage, "created_at") else 0,
        "新建商机": sum(1 for o in opps if o.created_at and o.created_at >= since),
        "新建报价": db.query(Quote).filter(Quote.created_at >= since).count(),
        "新建样品": db.query(Sample).filter(Sample.created_at >= since).count(),
        "客户备注": db.query(Note).filter(Note.created_at >= since).count()
        if hasattr(Note, "created_at") else 0,
    }
    return {
        "win_rate": win_rate,
        "won": len(won),
        "lost": len(lost),
        "avg_cycle_days": avg_cycle,
        "by_source": by_source,
        "by_country": by_country,
        "by_type": by_type,
        "stage_counts": stage_counts,
        "activity_30d": activity,
        "company_total": len(companies),
        "rotting_total": len(rotting_opportunities(db, now)),
    }
