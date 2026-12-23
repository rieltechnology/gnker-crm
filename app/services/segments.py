"""Batch C: saved customer segments.

A segment is a saved filter over companies: country / opportunity
stage / tag / last-contact within N days / channel presence
(has WhatsApp conversation, Messenger conversation, web chat, or
mail). Used by the company list (?segment=id) and the WhatsApp
broadcast recipient picker (segment members' phone numbers).
"""

import json
import re
from datetime import datetime, timedelta

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models import Company, CustomerTag, Opportunity, Person
from app.models.engagement import Segment

FILTER_KEYS = ("country", "stage", "tag", "last_contact_days", "channel")
CHANNELS = ("whatsapp", "messenger", "webchat", "email")
CHANNEL_LABELS = {
    "whatsapp": "有 WhatsApp 对话", "messenger": "有 Messenger 对话",
    "webchat": "有网站聊天", "email": "有邮件往来",
}


def parse_filters(raw: dict | None) -> dict:
    raw = raw or {}
    filters = {}
    for key in FILTER_KEYS:
        value = str(raw.get(key) or "").strip()
        if value:
            filters[key] = value
    if filters.get("channel") not in CHANNELS:
        filters.pop("channel", None)
    days = filters.get("last_contact_days", "")
    if days and not days.isdigit():
        filters.pop("last_contact_days", None)
    return filters


def segment_filters(segment: Segment) -> dict:
    try:
        return parse_filters(json.loads(segment.filters_json or "{}"))
    except Exception:
        return {}


def _channel_company_ids(db: Session, channel: str) -> set:
    ids = set()
    if channel == "whatsapp":
        from app.models import WhatsappMessage

        rows = (
            db.query(WhatsappMessage.company_id)
            .filter(WhatsappMessage.company_id.isnot(None))
            .distinct().all()
        )
    elif channel == "messenger":
        from app.models import MessengerConversation

        rows = (
            db.query(MessengerConversation.company_id)
            .filter(MessengerConversation.company_id.isnot(None))
            .distinct().all()
        )
    elif channel == "webchat":
        from app.models.web_chat import WebChatConversation

        rows = (
            db.query(WebChatConversation.company_id)
            .filter(WebChatConversation.company_id.isnot(None))
            .distinct().all()
        )
    elif channel == "email":
        from app.models import Message

        person_ids = {
            r[0] for r in db.query(Message.person_id)
            .filter(Message.person_id.isnot(None)).distinct().all()
        }
        if person_ids:
            rows = (
                db.query(Person.company_id)
                .filter(Person.id.in_(person_ids)).distinct().all()
            )
        else:
            rows = []
    else:
        rows = []
    ids.update(r[0] for r in rows if r[0])
    return ids


def _last_contact_company_ids(db: Session, days: int) -> set:
    """Companies with any inbound/outbound touch in the last N days
    (mail, WhatsApp, Messenger, web chat, opportunity update)."""
    since = datetime.utcnow() - timedelta(days=days)
    ids = set()
    from app.models import Message, WhatsappMessage
    from app.models.messenger import MessengerMessage
    from app.models.web_chat import WebChatConversation

    for model, col, when in (
        (WhatsappMessage, WhatsappMessage.company_id,
         WhatsappMessage.created_at),
        (WebChatConversation, WebChatConversation.company_id,
         WebChatConversation.last_message_at),
        (Opportunity, Opportunity.company_id, Opportunity.updated_at),
    ):
        rows = (
            db.query(col).filter(col.isnot(None), when >= since)
            .distinct().all()
        )
        ids.update(r[0] for r in rows if r[0])
    person_ids = {
        r[0] for r in db.query(Message.person_id)
        .filter(Message.person_id.isnot(None),
                Message.received_at >= since).distinct().all()
    }
    if person_ids:
        rows = (
            db.query(Person.company_id)
            .filter(Person.id.in_(person_ids)).distinct().all()
        )
        ids.update(r[0] for r in rows if r[0])
    return ids


def resolve_companies(db: Session, filters: dict) -> list[Company]:
    filters = parse_filters(filters)
    query = db.query(Company)
    if filters.get("country"):
        query = query.filter(Company.country == filters["country"])
    companies = query.order_by(Company.name.asc()).all()
    if filters.get("stage"):
        # Only ever filter with the enum object: comparing the PG enum
        # column to a raw string (value or NAME) 500s on Postgres.
        # Accept both the stored value ("询盘") and the member name
        # ("INQUIRY") in saved filters; unknown stage matches nothing.
        from app.models.opportunity import OpportunityStage

        stage_obj = None
        try:
            stage_obj = OpportunityStage(filters["stage"])
        except ValueError:
            stage_obj = OpportunityStage.__members__.get(filters["stage"])
        if stage_obj is None:
            companies = []
        else:
            stage_ids = {
                r[0] for r in db.query(Opportunity.company_id)
                .filter(Opportunity.stage == stage_obj)
                .distinct().all()
            }
            companies = [c for c in companies if c.id in stage_ids]
    if filters.get("tag"):
        tag_ids = {
            r[0] for r in db.query(CustomerTag.company_id)
            .filter(CustomerTag.company_id.isnot(None),
                    CustomerTag.name == filters["tag"])
            .distinct().all()
        }
        person_tag_ids = {
            r[0] for r in db.query(CustomerTag.person_id)
            .filter(CustomerTag.person_id.isnot(None),
                    CustomerTag.name == filters["tag"])
            .distinct().all()
        }
        if person_tag_ids:
            tag_ids.update(
                r[0] for r in db.query(Person.company_id)
                .filter(Person.id.in_(person_tag_ids)).distinct().all()
            )
        companies = [c for c in companies if c.id in tag_ids]
    if filters.get("channel"):
        channel_ids = _channel_company_ids(db, filters["channel"])
        companies = [c for c in companies if c.id in channel_ids]
    if filters.get("last_contact_days"):
        recent_ids = _last_contact_company_ids(
            db, int(filters["last_contact_days"])
        )
        companies = [c for c in companies if c.id in recent_ids]
    return companies


def segment_wa_ids(db: Session, segment: Segment) -> list[str]:
    """WhatsApp numbers of segment members (person phones, E.164
    digits). Opted-out numbers stay in the list — the broadcast
    pre-check excludes and counts them, so staff see the number."""
    companies = resolve_companies(db, segment_filters(segment))
    if not companies:
        return []
    people = (
        db.query(Person)
        .filter(Person.company_id.in_([c.id for c in companies]))
        .all()
    )
    wa_ids, seen = [], set()
    for person in people:
        digits = re.sub(r"\D", "", person.phone or "")
        if len(digits) >= 8 and digits not in seen:
            seen.add(digits)
            wa_ids.append(digits)
    return wa_ids


def describe(filters: dict) -> str:
    filters = parse_filters(filters)
    parts = []
    if filters.get("country"):
        parts.append(f"国家={filters['country']}")
    if filters.get("stage"):
        parts.append(f"阶段={filters['stage']}")
    if filters.get("tag"):
        parts.append(f"标签={filters['tag']}")
    if filters.get("last_contact_days"):
        parts.append(f"最近 {filters['last_contact_days']} 天有联系")
    if filters.get("channel"):
        parts.append(CHANNEL_LABELS.get(filters["channel"], filters["channel"]))
    return " · ".join(parts) or "全部客户"
