"""Shared customer profile rail for the three conversation consoles.

One builder feeds the WhatsApp / mail / Messenger right-hand pane:
identity + local time, stage stepper, tags, value & timing, quote /
PI / sample history, cross-channel timeline, similar customers and
next actions. Everything is read from real CRM rows — a section with
no data renders 暂无 in the template, never an invented number.
Estimates (local time, days in stage, average response) are labelled
as such in the template.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.company import Company
from app.models.documents import ProformaInvoice
from app.models.mail import Message, MessageDirection
from app.models.messenger import MessengerConversation, MessengerMessage
from app.models.opportunity import Opportunity, OpportunityStage
from app.models.person import Person
from app.models.quote import Quote, QuoteLineItem
from app.models.sample import Sample
from app.models.tag import CustomerTag
from app.models.task import Task, TaskStatus
from app.models.web_chat import WebChatConversation, WebChatMessage
from app.models.whatsapp import WhatsappMessage

# Stepper buckets: 询盘 → 报价 → 样品 → 成交. Negotiation counts as
# past the sample step; lost deals do not advance the stepper.
STEPS = ["询盘", "报价", "样品", "成交"]
_STAGE_STEP = {
    OpportunityStage.INQUIRY: 0,
    OpportunityStage.CONFIRMED: 0,
    OpportunityStage.QUOTE_SENT: 1,
    OpportunityStage.SAMPLE_SENT: 2,
    OpportunityStage.NEGOTIATION: 2,
    OpportunityStage.WON: 3,
}

# Country (English or Chinese, as typed in the CRM) -> IANA timezone.
# Only single-timezone or capital-city zones; multi-zone countries use
# the capital and the template labels the result 估算.
_COUNTRY_TZ = {
    "germany": "Europe/Berlin", "德国": "Europe/Berlin",
    "france": "Europe/Paris", "法国": "Europe/Paris",
    "italy": "Europe/Rome", "意大利": "Europe/Rome",
    "spain": "Europe/Madrid", "西班牙": "Europe/Madrid",
    "portugal": "Europe/Lisbon", "葡萄牙": "Europe/Lisbon",
    "netherlands": "Europe/Amsterdam", "荷兰": "Europe/Amsterdam",
    "belgium": "Europe/Brussels", "比利时": "Europe/Brussels",
    "poland": "Europe/Warsaw", "波兰": "Europe/Warsaw",
    "austria": "Europe/Vienna", "奥地利": "Europe/Vienna",
    "switzerland": "Europe/Zurich", "瑞士": "Europe/Zurich",
    "czech republic": "Europe/Prague", "czechia": "Europe/Prague",
    "捷克": "Europe/Prague",
    "hungary": "Europe/Budapest", "匈牙利": "Europe/Budapest",
    "romania": "Europe/Bucharest", "罗马尼亚": "Europe/Bucharest",
    "greece": "Europe/Athens", "希腊": "Europe/Athens",
    "sweden": "Europe/Stockholm", "瑞典": "Europe/Stockholm",
    "norway": "Europe/Oslo", "挪威": "Europe/Oslo",
    "denmark": "Europe/Copenhagen", "丹麦": "Europe/Copenhagen",
    "finland": "Europe/Helsinki", "芬兰": "Europe/Helsinki",
    "ireland": "Europe/Dublin", "爱尔兰": "Europe/Dublin",
    "united kingdom": "Europe/London", "uk": "Europe/London",
    "英国": "Europe/London",
    "turkey": "Europe/Istanbul", "土耳其": "Europe/Istanbul",
    "russia": "Europe/Moscow", "俄罗斯": "Europe/Moscow",
    "ukraine": "Europe/Kyiv", "乌克兰": "Europe/Kyiv",
    "united states": "America/New_York", "usa": "America/New_York",
    "us": "America/New_York", "美国": "America/New_York",
    "canada": "America/Toronto", "加拿大": "America/Toronto",
    "mexico": "America/Mexico_City", "墨西哥": "America/Mexico_City",
    "brazil": "America/Sao_Paulo", "巴西": "America/Sao_Paulo",
    "argentina": "America/Argentina/Buenos_Aires", "阿根廷": "America/Argentina/Buenos_Aires",
    "chile": "America/Santiago", "智利": "America/Santiago",
    "colombia": "America/Bogota", "哥伦比亚": "America/Bogota",
    "peru": "America/Lima", "秘鲁": "America/Lima",
    "uae": "Asia/Dubai", "united arab emirates": "Asia/Dubai",
    "阿联酋": "Asia/Dubai", "迪拜": "Asia/Dubai",
    "saudi arabia": "Asia/Riyadh", "沙特": "Asia/Riyadh",
    "qatar": "Asia/Qatar", "卡塔尔": "Asia/Qatar",
    "kuwait": "Asia/Kuwait", "科威特": "Asia/Kuwait",
    "israel": "Asia/Jerusalem", "以色列": "Asia/Jerusalem",
    "egypt": "Africa/Cairo", "埃及": "Africa/Cairo",
    "south africa": "Africa/Johannesburg", "南非": "Africa/Johannesburg",
    "nigeria": "Africa/Lagos", "尼日利亚": "Africa/Lagos",
    "kenya": "Africa/Nairobi", "肯尼亚": "Africa/Nairobi",
    "morocco": "Africa/Casablanca", "摩洛哥": "Africa/Casablanca",
    "india": "Asia/Kolkata", "印度": "Asia/Kolkata",
    "pakistan": "Asia/Karachi", "巴基斯坦": "Asia/Karachi",
    "bangladesh": "Asia/Dhaka", "孟加拉": "Asia/Dhaka",
    "china": "Asia/Shanghai", "中国": "Asia/Shanghai",
    "hong kong": "Asia/Hong_Kong", "香港": "Asia/Hong_Kong",
    "taiwan": "Asia/Taipei", "台湾": "Asia/Taipei",
    "japan": "Asia/Tokyo", "日本": "Asia/Tokyo",
    "south korea": "Asia/Seoul", "korea": "Asia/Seoul", "韩国": "Asia/Seoul",
    "singapore": "Asia/Singapore", "新加坡": "Asia/Singapore",
    "malaysia": "Asia/Kuala_Lumpur", "马来西亚": "Asia/Kuala_Lumpur",
    "thailand": "Asia/Bangkok", "泰国": "Asia/Bangkok",
    "vietnam": "Asia/Ho_Chi_Minh", "越南": "Asia/Ho_Chi_Minh",
    "indonesia": "Asia/Jakarta", "印度尼西亚": "Asia/Jakarta",
    "philippines": "Asia/Manila", "菲律宾": "Asia/Manila",
    "australia": "Australia/Sydney", "澳大利亚": "Australia/Sydney",
    "new zealand": "Pacific/Auckland", "新西兰": "Pacific/Auckland",
}

# Calling code -> timezone, for WhatsApp numbers when the company
# country is unknown. Longest-prefix match.
_CODE_TZ = {
    "49": "Europe/Berlin", "33": "Europe/Paris", "39": "Europe/Rome",
    "34": "Europe/Madrid", "351": "Europe/Lisbon", "31": "Europe/Amsterdam",
    "32": "Europe/Brussels", "48": "Europe/Warsaw", "43": "Europe/Vienna",
    "41": "Europe/Zurich", "420": "Europe/Prague", "36": "Europe/Budapest",
    "40": "Europe/Bucharest", "30": "Europe/Athens", "46": "Europe/Stockholm",
    "47": "Europe/Oslo", "45": "Europe/Copenhagen", "358": "Europe/Helsinki",
    "353": "Europe/Dublin", "44": "Europe/London", "90": "Europe/Istanbul",
    "7": "Europe/Moscow", "380": "Europe/Kyiv", "1": "America/New_York",
    "52": "America/Mexico_City", "55": "America/Sao_Paulo",
    "54": "America/Argentina/Buenos_Aires", "56": "America/Santiago",
    "57": "America/Bogota", "51": "America/Lima", "971": "Asia/Dubai",
    "966": "Asia/Riyadh", "974": "Asia/Qatar", "965": "Asia/Kuwait",
    "972": "Asia/Jerusalem", "20": "Africa/Cairo", "27": "Africa/Johannesburg",
    "234": "Africa/Lagos", "254": "Africa/Nairobi", "212": "Africa/Casablanca",
    "91": "Asia/Kolkata", "92": "Asia/Karachi", "880": "Asia/Dhaka",
    "86": "Asia/Shanghai", "852": "Asia/Hong_Kong", "886": "Asia/Taipei",
    "81": "Asia/Tokyo", "82": "Asia/Seoul", "65": "Asia/Singapore",
    "60": "Asia/Kuala_Lumpur", "66": "Asia/Bangkok", "84": "Asia/Ho_Chi_Minh",
    "62": "Asia/Jakarta", "63": "Asia/Manila", "61": "Australia/Sydney",
    "64": "Pacific/Auckland",
}


def local_time_for(country: str = "", phone: str = "",
                   country_code: str = "") -> dict | None:
    """Customer local time estimate, or None when unknown.

    Returns {time: "HH:MM", zone: IANA name, basis: 国家/号码}.
    """
    zone = _COUNTRY_TZ.get((country or "").strip().lower())
    basis = "按国家估算"
    if not zone and country_code:
        from app.services.geo_country import country_timezone

        zone = country_timezone(country_code)
        basis = "按来源国家估算"
    if not zone:
        digits = "".join(ch for ch in (phone or "") if ch.isdigit())
        for length in (3, 2, 1):
            zone = _CODE_TZ.get(digits[:length])
            if zone:
                break
        basis = "按号码区号估算"
    if not zone:
        return None
    try:
        now = datetime.now(timezone.utc).astimezone(ZoneInfo(zone))
    except ZoneInfoNotFoundError:
        return None
    return {"time": now.strftime("%H:%M"), "zone": zone, "basis": basis}


def _snippet(text: str, limit: int = 60) -> str:
    text = " ".join((text or "").split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _furthest_stage(opps: list[Opportunity]) -> dict | None:
    """Furthest stepper position across opportunities (lost ignored)."""
    best = None
    for opp in opps:
        step = _STAGE_STEP.get(opp.stage)
        if step is None:
            continue
        if best is None or step > best["step"] or (
            step == best["step"]
            and (opp.updated_at or datetime.min)
            > (best["opp"].updated_at or datetime.min)
        ):
            best = {"step": step, "opp": opp}
    if best is None:
        return None
    updated = best["opp"].updated_at
    days = None
    if updated:
        days = max(0, (datetime.utcnow() - updated).days)
    return {
        "step": best["step"],
        "steps": [
            {"label": label, "done": i <= best["step"]}
            for i, label in enumerate(STEPS)
        ],
        "stage_label": best["opp"].stage.value,
        "opp": best["opp"],
        "days_in_stage": days,
    }


def _avg_response_minutes(pairs_source: list[tuple[str, datetime, bool]]):
    """Mean first-reply minutes from (thread_key, at, is_inbound) rows."""
    by_thread: dict[str, list[tuple[datetime, bool]]] = {}
    for key, at, inbound in pairs_source:
        if at:
            by_thread.setdefault(key, []).append((at, inbound))
    diffs = []
    for rows in by_thread.values():
        rows.sort()
        pending = None
        for at, inbound in rows:
            if inbound and pending is None:
                pending = at
            elif not inbound and pending is not None:
                minutes = (at - pending).total_seconds() / 60
                if 0 <= minutes <= 7 * 24 * 60:
                    diffs.append(minutes)
                pending = None
    if not diffs:
        return None
    return round(sum(diffs) / len(diffs))


def _opt_out_rows(person, company) -> list[dict]:
    from app.services.opt_out import opt_out_summary

    return opt_out_summary(person=person, company=company)


def build_profile_rail(
    db: Session,
    company_id: int | None = None,
    person_id: int | None = None,
    phone_hint: str = "",
    country_hint: str = "",
    country_code_hint: str = "",
) -> dict | None:
    """Rail data for a linked company/person; None when unlinked."""
    person = db.get(Person, person_id) if person_id else None
    company = db.get(Company, company_id) if company_id else None
    if company is None and person is not None:
        company = db.get(Company, person.company_id)
    if company is None and person is None:
        return None

    opps: list[Opportunity] = []
    if company is not None:
        opps = (
            db.query(Opportunity)
            .filter(Opportunity.company_id == company.id)
            .order_by(Opportunity.updated_at.desc(), Opportunity.id.desc())
            .all()
        )
    opp_ids = [o.id for o in opps]

    # Tags (company + person).
    tag_conds = []
    if company is not None:
        tag_conds.append(CustomerTag.company_id == company.id)
    if person is not None:
        tag_conds.append(CustomerTag.person_id == person.id)
    tags = (
        db.query(CustomerTag)
        .filter(or_(*tag_conds))
        .order_by(CustomerTag.id.asc())
        .all()
        if tag_conds
        else []
    )

    # History: quotes / PIs / samples through the company's deals.
    quotes = (
        db.query(Quote)
        .filter(Quote.opportunity_id.in_(opp_ids))
        .order_by(Quote.created_at.desc(), Quote.id.desc())
        .limit(5)
        .all()
        if opp_ids
        else []
    )
    pis = (
        db.query(ProformaInvoice)
        .filter(ProformaInvoice.opportunity_id.in_(opp_ids))
        .order_by(ProformaInvoice.created_at.desc(), ProformaInvoice.id.desc())
        .limit(5)
        .all()
        if opp_ids
        else []
    )
    samples = (
        db.query(Sample)
        .filter(Sample.opportunity_id.in_(opp_ids))
        .order_by(Sample.created_at.desc(), Sample.id.desc())
        .limit(5)
        .all()
        if opp_ids
        else []
    )

    # Value: won deal amounts grouped by currency (never mixed).
    won_by_currency: dict[str, float] = {}
    for opp in opps:
        if opp.stage == OpportunityStage.WON and opp.amount:
            cur = opp.currency or "USD"
            won_by_currency[cur] = won_by_currency.get(cur, 0.0) + float(
                opp.amount
            )

    # Cross-channel timeline + last contact + response pairs.
    timeline: list[dict] = []
    response_rows: list[tuple[str, datetime, bool]] = []
    last_contact: datetime | None = None

    def _note(at):
        nonlocal last_contact
        if at and (last_contact is None or at > last_contact):
            last_contact = at

    mail_conds = []
    if company is not None:
        mail_conds.append(Message.company_id == company.id)
    if person is not None:
        mail_conds.append(Message.person_id == person.id)
        if person.email:
            like = f"%{person.email}%"
            mail_conds.append(Message.sender.ilike(like))
            mail_conds.append(Message.recipients.ilike(like))
    if mail_conds:
        for m in (
            db.query(Message)
            .filter(or_(*mail_conds), Message.is_deleted == False)  # noqa: E712
            .order_by(Message.received_at.desc().nulls_last(), Message.id.desc())
            .limit(10)
            .all()
        ):
            at = m.received_at or m.created_at
            _note(at)
            timeline.append(
                {
                    "icon": "✉️",
                    "channel": "邮件",
                    "at": at,
                    "text": _snippet(m.subject or m.body_text),
                    "who": "客户"
                    if m.direction == MessageDirection.INCOMING
                    else "我方",
                    "url": f"/mail/{m.id}",
                }
            )

    wa_conds = []
    if company is not None:
        wa_conds.append(WhatsappMessage.company_id == company.id)
    if person is not None:
        wa_conds.append(WhatsappMessage.person_id == person.id)
    if wa_conds:
        for m in (
            db.query(WhatsappMessage)
            .filter(or_(*wa_conds))
            .order_by(
                func.coalesce(
                    WhatsappMessage.received_at, WhatsappMessage.created_at
                ).desc(),
                WhatsappMessage.id.desc(),
            )
            .limit(30)
            .all()
        ):
            at = m.received_at or m.created_at
            inbound = m.direction == MessageDirection.INCOMING
            _note(at)
            if at:
                response_rows.append((f"wa:{m.wa_id}", at, inbound))
            timeline.append(
                {
                    "icon": "💬",
                    "channel": "WhatsApp",
                    "at": at,
                    "text": _snippet(m.body_text),
                    "who": "客户" if inbound else "我方",
                    "url": f"/whatsapp/{m.account_id}/{m.wa_id}",
                }
            )

    conv_conds = []
    if company is not None:
        conv_conds.append(MessengerConversation.company_id == company.id)
    if person is not None:
        conv_conds.append(MessengerConversation.person_id == person.id)
    if conv_conds:
        conv_ids = [
            c.id
            for c in db.query(MessengerConversation)
            .filter(or_(*conv_conds))
            .all()
        ]
        if conv_ids:
            for m in (
                db.query(MessengerMessage)
                .filter(MessengerMessage.conversation_id.in_(conv_ids))
                .order_by(
                    func.coalesce(
                        MessengerMessage.sent_at, MessengerMessage.created_at
                    ).desc(),
                    MessengerMessage.id.desc(),
                )
                .limit(30)
                .all()
            ):
                at = m.sent_at or m.created_at
                inbound = m.direction == "incoming"
                _note(at)
                if at:
                    response_rows.append((f"ms:{m.psid}", at, inbound))
                timeline.append(
                    {
                        "icon": "📘",
                        "channel": "Messenger",
                        "at": at,
                        "text": _snippet(m.body_text),
                        "who": "客户" if inbound else "我方",
                        "url": f"/messenger/{m.account_id}/{m.psid}",
                    }
                )

    if person is not None and person.email:
        web_convs = (
            db.query(WebChatConversation)
            .filter(
                func.lower(WebChatConversation.visitor_email)
                == person.email.lower()
            )
            .all()
        )
        if web_convs:
            for m in (
                db.query(WebChatMessage)
                .filter(
                    WebChatMessage.conversation_id.in_(
                        [c.id for c in web_convs]
                    )
                )
                .order_by(WebChatMessage.created_at.desc(), WebChatMessage.id.desc())
                .limit(10)
                .all()
            ):
                _note(m.created_at)
                timeline.append(
                    {
                        "icon": "🌐",
                        "channel": "网站聊天",
                        "at": m.created_at,
                        "text": _snippet(m.body),
                        "who": "客户" if m.sender == "visitor" else "我方",
                        "url": "/web-chat",
                    }
                )

    for opp in opps[:5]:
        timeline.append(
            {
                "icon": "🎯",
                "channel": "询盘/商机",
                "at": opp.created_at,
                "text": _snippet(f"{opp.title}（{opp.stage.value}）"),
                "who": "",
                "url": f"/opportunities/{opp.id}",
            }
        )

    timeline = [t for t in timeline if t["at"]]
    timeline.sort(key=lambda t: t["at"], reverse=True)
    timeline = timeline[:10]

    # Similar customers: same country first, then shared product
    # interest (same product on a quote line). Labelled by trait.
    similar: list[dict] = []
    if company is not None:
        seen = {company.id}
        if company.country:
            rows = (
                db.query(Company)
                .filter(
                    Company.country == company.country,
                    Company.id != company.id,
                )
                .order_by(Company.id.desc())
                .limit(5)
                .all()
            )
            for other in rows:
                seen.add(other.id)
                similar.append(
                    {"company": other, "trait": f"同国家 · {company.country}"}
                )
        if len(similar) < 5 and opp_ids:
            product_ids = [
                pid
                for (pid,) in db.query(QuoteLineItem.product_id)
                .join(Quote, Quote.id == QuoteLineItem.quote_id)
                .filter(
                    Quote.opportunity_id.in_(opp_ids),
                    QuoteLineItem.product_id.isnot(None),
                )
                .distinct()
                .all()
            ]
            if product_ids:
                other_opp_ids = [
                    oid
                    for (oid,) in db.query(Quote.opportunity_id)
                    .join(
                        QuoteLineItem,
                        QuoteLineItem.quote_id == Quote.id,
                    )
                    .filter(QuoteLineItem.product_id.in_(product_ids))
                    .distinct()
                    .all()
                    if oid and oid not in opp_ids
                ]
                if other_opp_ids:
                    rows = (
                        db.query(Company)
                        .join(
                            Opportunity,
                            Opportunity.company_id == Company.id,
                        )
                        .filter(Opportunity.id.in_(other_opp_ids))
                        .distinct()
                        .limit(5)
                        .all()
                    )
                    for other in rows:
                        if other.id in seen or len(similar) >= 5:
                            continue
                        seen.add(other.id)
                        similar.append(
                            {"company": other, "trait": "同产品兴趣"}
                        )
        for entry in similar:
            other_opps = (
                db.query(Opportunity)
                .filter(Opportunity.company_id == entry["company"].id)
                .all()
            )
            stage = _furthest_stage(other_opps)
            entry["stage_label"] = stage["stage_label"] if stage else "暂无商机"

    # Next actions: open tasks linked to company / person / deals.
    task_conds = []
    if company is not None:
        task_conds.append(
            (Task.related_type == "company") & (Task.related_id == company.id)
        )
    if person is not None:
        task_conds.append(
            (Task.related_type == "person") & (Task.related_id == person.id)
        )
    if opp_ids:
        task_conds.append(
            (Task.related_type == "opportunity")
            & (Task.related_id.in_(opp_ids))
        )
    tasks = (
        db.query(Task)
        .filter(Task.status == TaskStatus.OPEN, or_(*task_conds))
        .order_by(Task.due_date.asc().nulls_last(), Task.id.asc())
        .limit(10)
        .all()
        if task_conds
        else []
    )
    today = date.today()
    task_rows = [
        {"task": t, "overdue": bool(t.due_date and t.due_date < today)}
        for t in tasks
    ]

    last_quote = quotes[0] if quotes else None
    last_quote_days = None
    if last_quote is not None and last_quote.created_at:
        last_quote_days = max(
            0, (datetime.utcnow() - last_quote.created_at).days
        )

    return {
        "company": company,
        "person": person,
        "local_time": local_time_for(
            (company.country if company else "") or country_hint,
            phone_hint or (person.phone if person else ""),
            country_code=country_code_hint,
        ),
        "opt_out_rows": _opt_out_rows(person, company),
        "stage": _furthest_stage(opps),
        "opportunities": opps[:5],
        # Newest still-open deal: quote/task creation from the rail
        # prefills this so the new record lands on the live pipeline
        # instead of starting unlinked (batch2 ecosystem bridge).
        "latest_open_opp": next(
            (o for o in opps
             if o.stage not in (OpportunityStage.WON,
                                OpportunityStage.LOST)),
            None,
        ),
        "tags": tags,
        "won_by_currency": won_by_currency,
        "last_contact": last_contact,
        "last_quote": last_quote,
        "last_quote_days": last_quote_days,
        "avg_response_minutes": _avg_response_minutes(response_rows),
        "quotes": quotes,
        "pis": pis,
        "samples": samples,
        "timeline": timeline,
        "similar": similar,
        "tasks": task_rows,
    }
