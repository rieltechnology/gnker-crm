"""Cold-outreach reply monitor — "开发信回信".

A genuine reply to a sent outreach-sequence email is an INCOMING,
non-deleted message matching EITHER:

(a) sender match: the sender (case-insensitive) equals the contact
    email of a lead whose sequence has started, and the message was
    received at or after that sequence's start (started_at, falling
    back to created_at); or
(b) thread match: the message's In-Reply-To or References header
    contains the Message-ID of a sent sequence step
    (OutreachSend.message_id -> messages.message_id_header).

Both directions are needed: (a) is the same rule detect_replies
uses, while (b) also catches a reply sent from a different address
(a colleague answering for the buyer). Sequences in ANY state count
— detect_replies flips a sequence to REPLIED when it finds the
reply, and the reply must stay visible in the monitor afterwards.

Warm-up mail is excluded by design, with no sender allow/deny list:
a warm-up message's sender is never a lead's contact email, and its
headers never reference a sequence Message-ID — so it fails both
rules. Warm-up mail the account itself sends is OUTGOING and never
enters the incoming set.

No new tables, no migration: this only reads existing columns.
Nothing here sends mail or changes any sequence/lead state.
"""

from sqlalchemy.orm import Session

from app.models import (
    AcquisitionLead,
    Message,
    OutreachSend,
    OutreachSequence,
)
from app.models.mail import MessageDirection


def _started_sequences(db: Session) -> list[tuple[str, object]]:
    """(lowercased lead email, sequence start) for every sequence whose
    lead has a contact email. Start is started_at, falling back to
    created_at for sequences built without an explicit start."""
    rows = (
        db.query(OutreachSequence, AcquisitionLead.contact_email)
        .join(AcquisitionLead, OutreachSequence.lead_id == AcquisitionLead.id)
        .filter(AcquisitionLead.contact_email != "")
        .all()
    )
    out = []
    for seq, email in rows:
        start = seq.started_at or seq.created_at
        if start is None:
            continue
        out.append((email.strip().lower(), start))
    return out


def _sent_sequence_message_ids(db: Session) -> set[str]:
    """Message-ID headers of sent sequence steps."""
    rows = (
        db.query(Message.message_id_header)
        .join(OutreachSend, OutreachSend.message_id == Message.id)
        .filter(
            OutreachSend.status == "sent",
            Message.message_id_header != "",
        )
        .all()
    )
    return {row[0] for row in rows}


def _is_sequence_reply(
    message: Message,
    sender_starts: list[tuple[str, object]],
    sent_headers: set[str],
) -> bool:
    sender = (message.sender or "").strip().lower()
    if sender:
        received = message.received_at or message.created_at
        if received is not None:
            for email, start in sender_starts:
                if sender == email and received >= start:
                    return True
    in_reply_to = message.in_reply_to or ""
    references = message.references_header or ""
    if in_reply_to or references:
        for header in sent_headers:
            if header in in_reply_to or header in references:
                return True
    return False


def sequence_reply_messages(db: Session) -> list[Message]:
    """All genuine replies to sent outreach-sequence emails, newest
    first. Deduplicated by construction (one row per message)."""
    sender_starts = _started_sequences(db)
    sent_headers = _sent_sequence_message_ids(db)
    if not sender_starts and not sent_headers:
        return []
    incoming = (
        db.query(Message)
        .filter(
            Message.direction == MessageDirection.INCOMING,
            Message.is_deleted == False,  # noqa: E712
        )
        .order_by(Message.received_at.desc().nulls_last(), Message.id.desc())
        .all()
    )
    return [
        m for m in incoming if _is_sequence_reply(m, sender_starts, sent_headers)
    ]


def count_unread_sequence_replies(db: Session) -> int:
    """Unread replies in the monitor set — the sidebar badge number."""
    return sum(1 for m in sequence_reply_messages(db) if not m.is_read)
