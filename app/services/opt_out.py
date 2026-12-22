"""Batch C: opt-in/opt-out per channel.

STOP/unsubscribe keywords from a customer automatically opt them
out on that channel (person + company + conversation row), and
broadcast pre-checks exclude opted-out recipients with the count
shown. Staff can toggle flags manually from the profile rail.
Nothing here sends a message.
"""

import re
from datetime import datetime

from sqlalchemy.orm import Session

CHANNELS = ("whatsapp", "messenger", "email")
CHANNEL_LABELS = {"whatsapp": "WhatsApp", "messenger": "Messenger",
                  "email": "邮件"}

# Whole-message keywords (trimmed, punctuation-insensitive).
STOP_KEYWORDS = {
    "stop", "unsubscribe", "opt out", "opt-out", "remove me",
    "退订", "停止发送", "不要再发", "取消订阅",
}


def is_stop_keyword(text: str) -> bool:
    cleaned = re.sub(r"[\s\.\!。！,，]+", " ", (text or "").strip().lower())
    cleaned = cleaned.strip()
    return cleaned in STOP_KEYWORDS or cleaned.replace(" ", "") in {
        k.replace(" ", "") for k in STOP_KEYWORDS
    }


def _set_flags(obj, channel: str, opted_out: bool, source: str) -> None:
    attr = f"{channel}_opt_out"
    if hasattr(obj, attr):
        setattr(obj, attr, opted_out)
    if hasattr(obj, "opt_out_at"):
        obj.opt_out_at = datetime.utcnow() if opted_out else None
    if hasattr(obj, "opt_out_source"):
        obj.opt_out_source = source if opted_out else ""


def apply_opt_out(db: Session, channel: str, *, person=None, company=None,
                  conversation=None, source: str = "keyword") -> bool:
    """Mark opt-out on every record we have for this customer."""
    changed = False
    for obj in (person, company):
        if obj is not None:
            _set_flags(obj, channel, True, source)
            db.add(obj)
            changed = True
    if conversation is not None and hasattr(conversation, "opt_out"):
        conversation.opt_out = True
        db.add(conversation)
        changed = True
    if changed:
        db.commit()
    return changed


def set_opt_out(db: Session, channel: str, opted_out: bool, *,
                person=None, company=None, source: str = "manual") -> None:
    for obj in (person, company):
        if obj is not None:
            _set_flags(obj, channel, opted_out, source)
            db.add(obj)
    db.commit()


def is_opted_out(db: Session, channel: str, *, person_id=None,
                 company_id=None, wa_id: str = "") -> bool:
    """Broadcast pre-check: conversation flag, person, or company."""
    from app.models import Company, Person

    if wa_id:
        from app.models import WhatsappConversation

        conv = (
            db.query(WhatsappConversation)
            .filter(WhatsappConversation.wa_id == wa_id,
                    WhatsappConversation.opt_out == True)  # noqa: E712
            .first()
        )
        if conv is not None:
            return True
    attr = f"{channel}_opt_out"
    if person_id:
        person = db.get(Person, person_id)
        if person is not None and getattr(person, attr, False):
            return True
        if person is not None and not company_id:
            company_id = person.company_id
    if company_id:
        company = db.get(Company, company_id)
        if company is not None and getattr(company, attr, False):
            return True
    return False


def opt_out_summary(person=None, company=None) -> list[dict]:
    """Rail display rows: [{channel, label, opted_out}]."""
    rows = []
    for channel in CHANNELS:
        attr = f"{channel}_opt_out"
        opted = bool(
            (person is not None and getattr(person, attr, False))
            or (company is not None and getattr(company, attr, False))
        )
        rows.append({
            "channel": channel,
            "label": CHANNEL_LABELS[channel],
            "opted_out": opted,
        })
    return rows
