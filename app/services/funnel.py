"""Funnel batch (2026-12-23): built-in reply templates, acquisition
optimization and inquiry-to-deal optimization.

Guardrails unchanged: nothing here auto-sends outreach (sequence
sending still needs the outreach switch + explicit start), no prices
or certification claims in any built-in copy, partner-factory wording,
MOQ 10, samples 3-5 days charged-but-credited, production ~1 week,
1-year warranty. Permissions/ownership/site filters apply through
the normal ORM loader criteria; worker scans that must see every
record use skip_ownership_filter explicitly (same pattern as
pipeline.ensure_stuck_followup_tasks).
"""

from __future__ import annotations

import re
import secrets
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models import (
    AcquisitionCandidate,
    AcquisitionLead,
    CandidateStatus,
    Company,
    LeadStatus,
    Message,
    Opportunity,
    OutreachSend,
    OutreachSequence,
    OutreachTemplate,
    Quote,
    ReplyTemplate,
    Sample,
    SequenceStatus,
    Task,
    User,
)
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus
from app.services.app_settings import get_setting, set_setting

# ------------------------------------------------------------------
# 1. Built-in reply template library
# ------------------------------------------------------------------
# (seed_key, name, category, channel, body). English B2B copy with
# {name}/{company}/{product} placeholders (the reply-box inserter
# substitutes {name}; the rest stay for the sender to fill). No
# prices, no discounts, no certification claims.

_SIGN = "\n\nBest regards,\nAnna Yan\nSales Manager, RIELTECH (GNKER)"

BUILTIN_TEMPLATES: list[tuple[str, str, str, str, str]] = [
    ("first-reply", "首次回复询盘", "询盘", "all",
     "Dear {name},\n\nThank you for your inquiry about {product}. "
     "We are RIELTECH, a manufacturer-trader working with partner "
     "factories in Shenzhen, supplying presentation remotes and "
     "all-in-one PCs to distributors and integrators worldwide.\n\n"
     "To prepare an accurate quotation, could you share the quantity "
     "you are planning and the destination country? Our MOQ starts "
     "from 10 units, and OEM/ODM customisation (logo, packaging) is "
     "available." + _SIGN),
    ("ask-qty-country", "索要数量与国家", "询盘", "all",
     "Dear {name},\n\nThanks for getting back to us. So we can quote "
     "{product} correctly, please confirm:\n"
     "1) Estimated quantity for the first order\n"
     "2) Destination country / port\n"
     "3) Any customisation needed (logo, packaging, language)\n\n"
     "Once we have these, we will send the quotation right away."
     + _SIGN),
    ("quote-followup-1", "报价跟进 1（3天）", "报价跟进", "all",
     "Dear {name},\n\nJust following up on the quotation we sent for "
     "{product}. Please let me know if the quantity or configuration "
     "needs adjusting — we are happy to revise it to fit your "
     "project." + _SIGN),
    ("quote-followup-2", "报价跟进 2（7天）", "报价跟进", "all",
     "Dear {name},\n\nHope you are well. Checking whether the "
     "{product} quotation works for {company}, or if there is "
     "anything we should clarify on specifications, lead time or "
     "shipping. A sample can also be arranged if you would like to "
     "evaluate the quality first." + _SIGN),
    ("quote-followup-3", "报价跟进 3（14天）", "报价跟进", "all",
     "Dear {name},\n\nI will close the loop on the {product} "
     "quotation for now so I do not fill your inbox. If the project "
     "moves forward later, just reply to this email and we will pick "
     "it up immediately — the specifications and terms we discussed "
     "will still be on file." + _SIGN),
    ("sample-invite", "样品邀请", "样品", "all",
     "Dear {name},\n\nWould you like to evaluate a sample of "
     "{product} before placing a bulk order? Samples are prepared "
     "in 3-5 days. The sample fee is charged upfront and credited "
     "back against your first bulk order.\n\nPlease confirm the "
     "delivery address and contact phone, and we will arrange it."
     + _SIGN),
    ("sample-shipped", "样品寄出通知", "样品", "all",
     "Dear {name},\n\nYour {product} sample has been shipped. The "
     "tracking number is in the subject line / attached document — "
     "please let us know once it arrives, and feel free to share "
     "any questions during your evaluation." + _SIGN),
    ("sample-feedback", "样品反馈催询", "样品", "all",
     "Dear {name},\n\nHope the {product} sample arrived safely. How "
     "is the evaluation going? If everything meets your "
     "requirements, we can move to the bulk order — the sample fee "
     "will be credited against it. If anything needs adjusting, "
     "tell us and our partner factory can refine it." + _SIGN),
    ("pi-send", "PI 发送", "订单", "all",
     "Dear {name},\n\nPlease find attached the Proforma Invoice for "
     "your {product} order. Kindly review the items, quantity and "
     "terms, and arrange payment according to the bank details on "
     "the PI. Production will be scheduled as soon as payment is "
     "confirmed." + _SIGN),
    ("payment-reminder", "付款提醒", "订单", "all",
     "Dear {name},\n\nA gentle reminder on the Proforma Invoice for "
     "{product}. Once payment is confirmed we will lock the "
     "production slot with our partner factory right away. Please "
     "share the payment slip so we can verify quickly." + _SIGN),
    ("production-update", "生产进度", "订单", "all",
     "Dear {name},\n\nGood news — your {product} order is now in "
     "production at our partner factory in Shenzhen. Standard "
     "production takes about one week, and we will update you again "
     "with photos before shipment." + _SIGN),
    ("shipping-notice", "出货通知", "订单", "all",
     "Dear {name},\n\nYour {product} order has been shipped. The "
     "tracking / B/L details are attached. Please check the goods "
     "on arrival and let us know if anything is missing or damaged "
     "— every unit is covered by our 1-year warranty." + _SIGN),
    ("after-sales", "售后关怀", "售后", "all",
     "Dear {name},\n\nChecking in on the {product} units delivered "
     "to {company}. How are they performing in the field? All units "
     "carry a 1-year warranty, so if any issue comes up, send us "
     "the details and we will take care of it." + _SIGN),
    ("exhibition-followup", "展会后跟进", "获客", "all",
     "Dear {name},\n\nIt was a pleasure meeting you at the "
     "exhibition. As discussed, we supply {product} to distributors "
     "and integrators, with OEM/ODM customisation through our "
     "partner factories in Shenzhen and an MOQ from 10 units.\n\n"
     "Shall I send the catalogue and a quotation for your market?"
     + _SIGN),
    ("reawaken", "沉默唤醒", "获客", "all",
     "Dear {name},\n\nIt has been a while since we last spoke about "
     "{product}. We have updated models and packaging options since "
     "then, and I would be glad to send the latest catalogue if it "
     "is useful for {company}. No obligation at all." + _SIGN),
    ("oem-explain", "OEM 定制说明", "询盘", "all",
     "Dear {name},\n\nOn customisation for {product}: we can print "
     "your logo on the product and packaging, adjust colours and "
     "language, and prepare retail or bulk packaging through our "
     "partner factories in Shenzhen. Please share your artwork "
     "files and target quantity, and we will confirm feasibility "
     "and lead time." + _SIGN),
    ("lead-time", "交期说明", "询盘", "all",
     "Dear {name},\n\nOn lead time for {product}: samples take 3-5 "
     "days to prepare, and standard bulk production takes about "
     "one week after payment confirmation, depending on quantity "
     "and customisation. We will confirm the exact schedule on the "
     "Proforma Invoice." + _SIGN),
    ("price-decline", "拒绝降价（婉转）", "谈判", "all",
     "Dear {name},\n\nThank you for your feedback on the pricing. "
     "The quotation already reflects our best distributor terms "
     "for this quantity, with quality control and a 1-year "
     "warranty included. If the quantity can be increased, we can "
     "review the tier together; otherwise I would rather keep the "
     "quality and service level you can rely on." + _SIGN),
    ("wa-first", "WhatsApp 首次回复", "WhatsApp", "whatsapp",
     "Hi {name}, thanks for your message about {product}. We supply "
     "distributors worldwide, MOQ from 10 units. Could you share "
     "the quantity and destination country so I can prepare a "
     "quotation?"),
    ("wa-quote-follow", "WhatsApp 报价跟进", "WhatsApp", "whatsapp",
     "Hi {name}, just checking if you had a chance to review the "
     "{product} quotation. Happy to adjust quantity or "
     "configuration if needed."),
    ("wa-sample", "WhatsApp 样品邀请", "WhatsApp", "whatsapp",
     "Hi {name}, would a sample of {product} help your evaluation? "
     "Samples are ready in 3-5 days and the fee is credited "
     "against your first bulk order."),
    ("wa-shipping", "WhatsApp 出货通知", "WhatsApp", "whatsapp",
     "Hi {name}, your {product} order has shipped — tracking "
     "details are on the way by email. Please let me know once it "
     "arrives."),
    ("wa-reawaken", "WhatsApp 沉默唤醒", "WhatsApp", "whatsapp",
     "Hi {name}, hope you are well. We have updated {product} "
     "models since we last spoke — shall I send the latest "
     "catalogue for {company}?"),
]

_SEED_FLAG = "builtin_reply_templates_seeded_v1"


def ensure_builtin_templates(db: Session, force: bool = False) -> int:
    """Seed the built-in library once (idempotent by seed_key).

    Seeded rows are ordinary templates: editable and deletable. The
    app_settings flag stops a deleted built-in from resurrecting on
    the next page load; force=True is the explicit 恢复内置模板
    action and only re-adds missing keys.
    """
    if not force and get_setting(db, _SEED_FLAG):
        return 0
    existing = {
        row.seed_key
        for row in db.query(ReplyTemplate.seed_key)
        .filter(ReplyTemplate.seed_key != "")
        .all()
    }
    created = 0
    for key, name, category, channel, body in BUILTIN_TEMPLATES:
        if key in existing:
            continue
        db.add(ReplyTemplate(
            name=name, category=category, channel=channel, body=body,
            seed_key=key, is_builtin=True,
        ))
        created += 1
    set_setting(db, _SEED_FLAG, "1")
    db.commit()
    return created


# ------------------------------------------------------------------
# 2. Acquisition optimization
# ------------------------------------------------------------------

def _domain(value: str) -> str:
    from app.services.candidate_mining import normalize_domain

    return normalize_domain(value or "")


def candidate_flags(db: Session, candidates) -> dict[int, list[str]]:
    """Duplicate-domain / already-contacted flags for the review queue.

    A candidate is flagged when its domain matches another candidate
    (any status), an existing lead, or an existing company — the
    reviewer sees 重复域名 / 已联系 before approving a second copy.
    """
    cand_domains: dict[str, list[int]] = {}
    for row in db.query(AcquisitionCandidate.id, AcquisitionCandidate.website).all():
        d = _domain(row.website)
        if d:
            cand_domains.setdefault(d, []).append(row.id)
    lead_domains = {
        _domain(r.website)
        for r in db.query(AcquisitionLead.website).all() if _domain(r.website)
    }
    company_domains = {
        _domain(r.website)
        for r in db.query(Company.website).all() if _domain(r.website)
    }
    flags: dict[int, list[str]] = {}
    for cand in candidates:
        d = _domain(cand.website)
        if not d:
            continue
        marks = []
        if len(cand_domains.get(d, [])) > 1:
            marks.append("重复域名")
        if d in lead_domains:
            marks.append("已联系")
        elif d in company_domains:
            marks.append("已有客户")
        if marks:
            flags[cand.id] = marks
    return flags


def bulk_screen_candidates(db: Session, ids: list[int], limit: int = 20) -> dict:
    """One-click batch AI screening for checked pending candidates.

    Reuses candidate_ai.screen_candidate (proposal only — nothing is
    imported or sent). Capped so one click cannot burn the AI quota;
    failures leave ai_screened_at NULL for the normal retry rotation.
    """
    from app.services import candidate_ai

    targets = (
        db.query(AcquisitionCandidate)
        .filter(
            AcquisitionCandidate.id.in_(ids[:limit]),
            AcquisitionCandidate.status == CandidateStatus.PENDING,
        )
        .order_by(AcquisitionCandidate.icp_score.desc())
        .all()
        if ids else []
    )
    done = failed = 0
    for cand in targets:
        try:
            candidate_ai.screen_candidate(db, cand)
            db.commit()
            done += 1
        except Exception:
            db.rollback()
            failed += 1
    return {"screened": done, "failed": failed, "capped": len(ids) > limit}


# --- lead temperature ------------------------------------------------

TEMP_LABELS = {"hot": "🔥 高意向", "warm": "温", "cold": "冷", "": "未评"}


def compute_temperature(db: Session, lead: AcquisitionLead,
                        now: datetime | None = None) -> tuple[str, int, datetime | None]:
    """Engagement score from sequence sends' mail opens + reply state.

    Reply/qualified = hot. Opens decay: an open in the last 7 days
    counts full, older opens count less. Bounced/dead = cold.
    Click tracking does not exist for outreach mail, so opens +
    replies are the honest signals (labelled as such in the UI).
    """
    now = now or datetime.utcnow()
    if lead.status in (LeadStatus.REPLIED, LeadStatus.QUALIFIED):
        return "hot", 100, lead.updated_at
    if lead.status == LeadStatus.DEAD or lead.email_invalid:
        return "cold", 0, None
    score = 0
    last: datetime | None = None
    if lead.sequence is not None:
        rows = (
            db.query(OutreachSend, Message)
            .outerjoin(Message, Message.id == OutreachSend.message_id)
            .filter(OutreachSend.sequence_id == lead.sequence.id,
                    OutreachSend.status == "sent")
            .all()
        )
        for _send, msg in rows:
            if msg is None or not msg.open_count:
                continue
            opened = msg.last_opened_at or msg.first_opened_at
            if opened and (last is None or opened > last):
                last = opened
            age_days = (now - opened).days if opened else 99
            score += min(msg.open_count, 3) * (15 if age_days <= 7 else 6)
    score = min(score, 90)
    temp = "hot" if score >= 30 else "warm" if score >= 10 else "cold"
    return temp, score, last


def refresh_lead_temperatures(db: Session, limit: int = 500) -> dict:
    """Recompute stored temperature for active leads (worker + page)."""
    leads = (
        db.query(AcquisitionLead)
        .filter(AcquisitionLead.status.in_(
            [LeadStatus.NEW, LeadStatus.CONTACTED,
             LeadStatus.REPLIED, LeadStatus.QUALIFIED]))
        .order_by(AcquisitionLead.updated_at.desc())
        .limit(limit)
        .all()
    )
    counts = {"hot": 0, "warm": 0, "cold": 0}
    for lead in leads:
        temp, score, last = compute_temperature(db, lead)
        lead.temperature, lead.temp_score = temp, score
        if last:
            lead.last_engaged_at = last
        counts[temp] = counts.get(temp, 0) + 1
    db.commit()
    return counts


def hot_leads(db: Session, limit: int = 5) -> list[AcquisitionLead]:
    return (
        db.query(AcquisitionLead)
        .filter(AcquisitionLead.temperature == "hot",
                AcquisitionLead.status.in_(
                    [LeadStatus.CONTACTED, LeadStatus.REPLIED,
                     LeadStatus.QUALIFIED]))
        .order_by(AcquisitionLead.temp_score.desc(),
                  AcquisitionLead.last_engaged_at.desc())
        .limit(limit)
        .all()
    )


# --- A/B subject test + recipient-timezone send window ---------------

def ab_variant_for(lead: AcquisitionLead, template: OutreachTemplate) -> str:
    """Stable 50/50 split by lead id when subject_b is set."""
    if not (template.subject_b or "").strip():
        return "a"
    return "b" if lead.id % 2 else "a"


def ab_stats(db: Session) -> list[dict]:
    """Per-step A/B sends/opens/replies (opens via mail tracking)."""
    rows = (
        db.query(OutreachSend, Message)
        .outerjoin(Message, Message.id == OutreachSend.message_id)
        .filter(OutreachSend.status == "sent",
                OutreachSend.ab_variant.in_(["a", "b"]))
        .all()
    )
    stats: dict[tuple[int, str], dict] = {}
    for send, msg in rows:
        key = (send.step, send.ab_variant)
        bucket = stats.setdefault(key, {
            "step": send.step, "variant": send.ab_variant,
            "sent": 0, "opened": 0, "open_rate": None})
        bucket["sent"] += 1
        if msg is not None and msg.open_count:
            bucket["opened"] += 1
    for bucket in stats.values():
        if bucket["sent"]:
            bucket["open_rate"] = round(
                bucket["opened"] * 100 / bucket["sent"], 1)
    return [stats[k] for k in sorted(stats)]


_COUNTRY_TZ_EXTRA = {
    "usa": "America/New_York", "u.s.a.": "America/New_York",
    "united states of america": "America/New_York",
    "uk": "Europe/London", "england": "Europe/London",
    "uae": "Asia/Dubai", "korea": "Asia/Seoul",
    "czech republic": "Europe/Prague", "turkiye": "Europe/Istanbul",
    "viet nam": "Asia/Ho_Chi_Minh",
}


def lead_timezone(country: str) -> str:
    """IANA tz for a lead's free-text country ('' = unknown, never guess
    beyond the exact name/code tables)."""
    from app.services.geo_country import COUNTRIES, country_timezone

    raw = (country or "").strip()
    if not raw:
        return ""
    tz = country_timezone(raw)
    if tz:
        return tz
    lowered = raw.lower()
    if lowered in _COUNTRY_TZ_EXTRA:
        return _COUNTRY_TZ_EXTRA[lowered]
    for _code, (name, zone) in COUNTRIES.items():
        if name.lower() == lowered:
            return zone
    return ""


def next_send_window(country: str, now_utc: datetime) -> datetime | None:
    """Next recipient-local business window (Mon-Fri 09:00-17:00).

    Returns None when the country is unknown or now is already inside
    the window (send immediately); otherwise the UTC time the window
    next opens. Only defers — never sends by itself.
    """
    zone_name = lead_timezone(country)
    if not zone_name:
        return None
    zone = ZoneInfo(zone_name)
    local = now_utc.replace(tzinfo=timezone.utc).astimezone(zone)
    if local.weekday() < 5 and 9 <= local.hour < 17:
        return None
    candidate = local.replace(hour=9, minute=0, second=0, microsecond=0)
    if local.hour >= 17 or local.weekday() >= 5:
        candidate += timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc).replace(tzinfo=None)


# --- acquisition funnel + source quality -----------------------------

def acquisition_funnel(db: Session) -> dict:
    """挖掘→筛选→联系→回复→商机 counts + per-source quality."""
    mined = db.query(AcquisitionCandidate).count()
    screened = db.query(AcquisitionCandidate).filter(
        AcquisitionCandidate.ai_screened_at.isnot(None)).count()
    imported = db.query(AcquisitionCandidate).filter(
        AcquisitionCandidate.status == CandidateStatus.IMPORTED).count()
    contacted = db.query(AcquisitionLead).filter(
        AcquisitionLead.status.in_(
            [LeadStatus.CONTACTED, LeadStatus.REPLIED,
             LeadStatus.QUALIFIED])).count()
    replied = db.query(AcquisitionLead).filter(
        AcquisitionLead.status.in_(
            [LeadStatus.REPLIED, LeadStatus.QUALIFIED])).count()
    deals = db.query(AcquisitionLead).filter(
        AcquisitionLead.opportunity_id.isnot(None)).count()
    stages = [
        ("挖掘候选", mined), ("AI 已筛选", screened),
        ("导入线索", imported), ("已联系", contacted),
        ("已回复", replied), ("转商机", deals),
    ]
    funnel = []
    for i, (label, count) in enumerate(stages):
        prev = stages[i - 1][1] if i else 0
        funnel.append({
            "label": label, "count": count,
            "rate": round(count * 100 / prev, 1) if prev else None,
        })
    by_source: dict[str, dict] = {}
    for lead in db.query(AcquisitionLead).all():
        src = (lead.source or "未标注").strip() or "未标注"
        row = by_source.setdefault(src, {
            "source": src, "leads": 0, "replied": 0, "deals": 0,
            "reply_rate": None})
        row["leads"] += 1
        if lead.status in (LeadStatus.REPLIED, LeadStatus.QUALIFIED):
            row["replied"] += 1
        if lead.opportunity_id:
            row["deals"] += 1
    for row in by_source.values():
        if row["leads"]:
            row["reply_rate"] = round(row["replied"] * 100 / row["leads"], 1)
    sources = sorted(by_source.values(),
                       key=lambda r: (r["reply_rate"] or 0), reverse=True)
    return {"stages": funnel, "by_source": sources}


# --- duplicate company suggestions -----------------------------------

_COMPANY_SUFFIX_RE = re.compile(
    r"\b(ltd|limited|llc|inc|gmbh|co|company|corp|corporation|s\.?a\.?|"
    r"b\.?v\.?|s\.?r\.?l\.?|pte|pty|trading|international|group)\b\.?",
    re.IGNORECASE)


def _norm_company_name(name: str) -> str:
    cleaned = _COMPANY_SUFFIX_RE.sub(" ", (name or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", cleaned).strip()


def duplicate_company_suggestions(db: Session, limit: int = 20) -> list[dict]:
    """Fuzzy name / same-domain company pairs worth merging (proposal
    only — merging stays a human action on the company page)."""
    companies = (
        db.query(Company)
        .filter(Company.deleted_at.is_(None))
        .order_by(Company.id)
        .limit(1000)
        .all()
    )
    suggestions = []
    seen: set[tuple[int, int]] = set()
    by_domain: dict[str, list[Company]] = {}
    for comp in companies:
        d = _domain(comp.website)
        if d:
            by_domain.setdefault(d, []).append(comp)
    for domain, group in by_domain.items():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                pair = (group[i].id, group[j].id)
                seen.add(pair)
                suggestions.append({
                    "a": group[i], "b": group[j],
                    "reason": f"同一域名 {domain}", "score": 100})
    norms = [(c, _norm_company_name(c.name)) for c in companies]
    for i in range(len(norms)):
        for j in range(i + 1, len(norms)):
            a, na = norms[i]
            b, nb = norms[j]
            if (a.id, b.id) in seen or not na or not nb:
                continue
            ratio = SequenceMatcher(None, na, nb).ratio()
            if ratio >= 0.82:
                suggestions.append({
                    "a": a, "b": b,
                    "reason": f"公司名相似 {int(ratio * 100)}%",
                    "score": int(ratio * 100)})
    suggestions.sort(key=lambda s: -s["score"])
    return suggestions[:limit]


# ------------------------------------------------------------------
# 3. Inquiry-to-deal optimization
# ------------------------------------------------------------------

OPEN_STAGES = [
    OpportunityStage.INQUIRY, OpportunityStage.CONFIRMED,
    OpportunityStage.QUOTE_SENT, OpportunityStage.SAMPLE_SENT,
    OpportunityStage.NEGOTIATION,
]
LOST_REASONS = ["价格", "交期", "无回复", "竞品", "需求不符", "其他"]

# Stage base win probability (%) before stall/engagement adjustments.
_STAGE_BASE = {
    OpportunityStage.INQUIRY: 10,
    OpportunityStage.CONFIRMED: 25,
    OpportunityStage.QUOTE_SENT: 40,
    OpportunityStage.SAMPLE_SENT: 55,
    OpportunityStage.NEGOTIATION: 70,
    OpportunityStage.WON: 100,
    OpportunityStage.LOST: 0,
}


def predicted_probability(db: Session, opp: Opportunity,
                          now: datetime | None = None) -> int:
    """Heuristic win probability: stage base, minus stall decay,
    plus quote-view engagement. Labelled 预测 in the UI — it never
    overwrites the human-entered probability."""
    now = now or datetime.utcnow()
    base = _STAGE_BASE.get(opp.stage, 10)
    if opp.stage in (OpportunityStage.WON, OpportunityStage.LOST):
        return base
    changed = opp.stage_changed_at or opp.updated_at or opp.created_at
    stall_days = max(0, (now - changed).days) if changed else 0
    prob = base - min(30, stall_days * 2)
    views = sum(q.view_count or 0 for q in opp.quotes)
    if views:
        prob += min(15, views * 5)
    return max(2, min(95, prob))


def weighted_pipeline(db: Session) -> dict:
    """Expected-close amount per currency (amount x predicted %)."""
    totals: dict[str, float] = {}
    open_total: dict[str, float] = {}
    opps = (
        db.query(Opportunity)
        .filter(Opportunity.stage.in_(OPEN_STAGES),
                Opportunity.deleted_at.is_(None))
        .all()
    )
    for opp in opps:
        if opp.amount is None:
            continue
        cur = opp.currency or "USD"
        amount = float(opp.amount)
        open_total[cur] = open_total.get(cur, 0) + amount
        totals[cur] = totals.get(cur, 0) + amount * \
            predicted_probability(db, opp) / 100
    return {"weighted": totals, "open_total": open_total,
            "open_count": len(opps)}


def lost_reason_stats(db: Session) -> list[dict]:
    counts: dict[str, int] = {}
    for (reason,) in (
        db.query(Opportunity.lost_reason)
        .filter(Opportunity.stage == OpportunityStage.LOST,
                Opportunity.deleted_at.is_(None))
        .all()
    ):
        key = (reason or "").strip() or "未填写"
        # Bucket free text under its leading category when present.
        for cat in LOST_REASONS:
            if key.startswith(cat):
                key = cat
                break
        counts[key] = counts.get(key, 0) + 1
    total = sum(counts.values())
    return [
        {"reason": k, "count": v,
         "rate": round(v * 100 / total, 1) if total else None}
        for k, v in sorted(counts.items(), key=lambda kv: -kv[1])
    ]


def record_stage_change(opp: Opportunity, new_stage: OpportunityStage,
                        lost_reason: str = "",
                        now: datetime | None = None) -> str:
    """Apply a stage move with funnel bookkeeping. Returns an error
    string ('' = ok). 丢单 requires a reason; 成交 stamps won_at."""
    now = now or datetime.utcnow()
    if new_stage == OpportunityStage.LOST:
        reason = (lost_reason or opp.lost_reason or "").strip()
        if not reason:
            return "丢单必须填写输单原因（价格/交期/无回复/竞品/需求不符/其他）"
        opp.lost_reason = reason[:100]
    if opp.stage != new_stage:
        opp.stage = new_stage
        opp.stage_changed_at = now
    if new_stage == OpportunityStage.WON and not opp.won_at:
        opp.won_at = now
    return ""


# --- SLA + stall tasks + repurchase reminders ------------------------

SLA_WARN_HOURS = 4
SLA_ESCALATE_HOURS = 24
_FUNNEL_TASK_MARKER = "[funnel]"


def sla_overdue(db: Session, now: datetime | None = None,
                skip_ownership: bool = False) -> list[dict]:
    """Inquiry-stage deals waiting past the SLA warn threshold."""
    now = now or datetime.utcnow()
    cutoff = now - timedelta(hours=SLA_WARN_HOURS)
    query = db.query(Opportunity, Company.name)
    if skip_ownership:
        query = query.execution_options(skip_ownership_filter=True)
    rows = (
        query
        .join(Company, Opportunity.company_id == Company.id)
        .filter(Opportunity.stage == OpportunityStage.INQUIRY,
                Opportunity.deleted_at.is_(None),
                Opportunity.created_at <= cutoff)
        .order_by(Opportunity.created_at)
        .all()
    )
    out = []
    for opp, company_name in rows:
        hours = (now - opp.created_at).total_seconds() / 3600
        out.append({
            "opp": opp, "company": company_name,
            "hours": round(hours, 1),
            "escalated": hours >= SLA_ESCALATE_HOURS,
        })
    return out


def _ensure_task(db: Session, *, marker: str, title: str,
                 related_type: str, related_id: int,
                 owner_user_id, due: date, notes: str) -> bool:
    """Idempotent auto-task: one open task per marker+record, and a
    completed one is not recreated for the same marker."""
    existing = (
        db.query(Task)
        .execution_options(skip_ownership_filter=True)
        .filter(Task.related_type == related_type,
                Task.related_id == related_id,
                Task.notes.like(f"%{marker}%"))
        .first()
    )
    if existing is not None:
        return False
    db.add(Task(
        title=title, status=TaskStatus.OPEN, due_date=due,
        related_type=related_type, related_id=related_id,
        owner_user_id=owner_user_id,
        notes=f"{_FUNNEL_TASK_MARKER} {marker} {notes}",
    ))
    return True


def run_funnel_automation(db: Session,
                          now: datetime | None = None) -> dict:
    """Worker scan: SLA escalation notifications, stage-stall tasks,
    sample-feedback tasks, repurchase reminders. Creates tasks and
    notifications only — never sends customer mail/messages."""
    from app.services.functional import notify

    now = now or datetime.utcnow()
    today = now.date()
    stats = {"sla_notified": 0, "escalated": 0, "tasks": 0}

    managers = [
        u.id for u in db.query(User)
        .filter(User.is_active == True)  # noqa: E712
        .all()
        if u.effective_role in ("admin", "manager")
    ]
    for item in sla_overdue(db, now, skip_ownership=True):
        opp = item["opp"]
        if opp.owner_user_id:
            notify(db, opp.owner_user_id, "sla",
                   f"询盘 SLA 超时：{opp.title}",
                   f"{item['company']} 的询盘已等待 {item['hours']} 小时未推进",
                   f"/opportunities/{opp.id}",
                   dedupe_key=f"sla:{opp.id}:{today.isoformat()}")
            stats["sla_notified"] += 1
        if item["escalated"]:
            for uid in managers:
                if uid == opp.owner_user_id:
                    continue
                notify(db, uid, "sla_escalation",
                       f"询盘升级：{opp.title}",
                       f"{item['company']} 询盘超时 {item['hours']} 小时，"
                       "请主管跟进",
                       f"/opportunities/{opp.id}",
                       dedupe_key=f"sla-esc:{opp.id}:{today.isoformat()}")
            stats["escalated"] += 1

    opps = (
        db.query(Opportunity)
        .execution_options(skip_ownership_filter=True)
        .filter(Opportunity.deleted_at.is_(None))
        .all()
    )
    for opp in opps:
        changed = opp.stage_changed_at or opp.updated_at or opp.created_at
        stall_days = (now - changed).days if changed else 0
        if opp.stage == OpportunityStage.QUOTE_SENT and stall_days >= 3:
            if _ensure_task(
                    db, marker=f"quote-stall:{opp.id}:{changed.date()}",
                    title=f"报价跟进：{opp.title}",
                    related_type="opportunity", related_id=opp.id,
                    owner_user_id=opp.owner_user_id, due=today,
                    notes=f"报价已发 {stall_days} 天未推进，联系客户确认。"):
                stats["tasks"] += 1
        if opp.stage == OpportunityStage.WON and opp.won_at:
            won_days = (now - opp.won_at).days
            for milestone in (60, 90):
                if won_days >= milestone:
                    if _ensure_task(
                            db, marker=f"repurchase:{opp.id}:{milestone}",
                            title=f"复购关怀（{milestone}天）：{opp.title}",
                            related_type="opportunity", related_id=opp.id,
                            owner_user_id=opp.owner_user_id, due=today,
                            notes="成交后定期关怀，询问使用情况与复购计划。"):
                        stats["tasks"] += 1

    samples = (
        db.query(Sample, Opportunity)
        .execution_options(skip_ownership_filter=True)
        .join(Opportunity, Sample.opportunity_id == Opportunity.id)
        .filter(Sample.delivered_date.isnot(None),
                Opportunity.deleted_at.is_(None))
        .all()
    )
    for sample, opp in samples:
        if (sample.feedback or "").strip():
            continue
        if (today - sample.delivered_date).days >= 7:
            if _ensure_task(
                    db, marker=f"sample-feedback:{sample.id}",
                    title=f"样品反馈跟进：{sample.product_name}",
                    related_type="opportunity", related_id=opp.id,
                    owner_user_id=opp.owner_user_id, due=today,
                    notes="样品签收已 7 天未记录反馈，联系客户确认评估结果。"):
                stats["tasks"] += 1
    db.commit()
    return stats


# --- quote view tracking ----------------------------------------------

def ensure_quote_view_token(db: Session, quote: Quote) -> str:
    if not quote.view_token:
        quote.view_token = secrets.token_urlsafe(24)
        db.add(quote)
        db.commit()
    return quote.view_token


def record_quote_view(db: Session, token: str) -> Quote | None:
    if not token:
        return None
    quote = (
        db.query(Quote)
        .execution_options(skip_ownership_filter=True)
        .filter(Quote.view_token == token)
        .first()
    )
    if quote is None:
        return None
    now = datetime.utcnow()
    quote.view_count = (quote.view_count or 0) + 1
    quote.first_viewed_at = quote.first_viewed_at or now
    quote.last_viewed_at = now
    if getattr(quote, "status", "") == "sent":
        quote.status = "viewed"
        quote.status_at = now
    db.add(quote)
    db.commit()
    return quote
