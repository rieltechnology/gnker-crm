"""WhatsApp QR channel (unofficial Baileys protocol) models.

COMPLETELY SEPARATE from the official Cloud API tables
(`whatsapp_accounts` / `whatsapp_conversations` /
`whatsapp_messages`): the QR channel is a throwaway-number trial
over an unofficial protocol, so its accounts, conversations and
messages live in their own tables and never mix with official
customer conversations, broadcast quotas or automation.

Multi small-number support (2026-12-28): each throwaway number is
a `WhatsappQrAccount` row with its own enabled switch, risk
confirmation and gateway session (auth dir per account in the
gateway). Conversations belong to exactly one account, so the
same peer talking to two small numbers is two isolated
conversations. The company numbers 180/188 are blacklisted for
every account (enforced in app/services/whatsapp_qr.py).

All status / direction columns are plain varchar — never Postgres
enums (same rule as Messenger/WhatsApp; Alembic does not create
enum types for new columns).
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

DIRECTION_INCOMING = "incoming"
DIRECTION_OUTGOING = "outgoing"

STATUS_RECEIVED = "received"
STATUS_SENT = "sent"
STATUS_FAILED = "failed"


class WhatsappQrAccount(Base):
    """One throwaway small number on the QR channel.

    `phone` is the number the admin declared; the gateway reports
    the actually-bound number (me_phone) and the router hard-
    rejects a mismatch or a blacklisted company number.
    """

    __tablename__ = "whatsapp_qr_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    label: Mapped[str] = mapped_column(String(80), default="")
    phone: Mapped[str] = mapped_column(
        String(30), nullable=False, unique=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    risk_confirmed_at: Mapped[str] = mapped_column(String(40), default="")
    last_error: Mapped[str] = mapped_column(Text, default="")
    # Warm-up clock: first time the gateway session connected.
    # Daily cap ramps 5->30 over the first 7 days from here
    # (app.services.whatsapp_qr.daily_limit_for).
    first_connected_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Circuit breaker: "" healthy, "broken" = ban/logout anomaly
    # auto-disabled this account and moved its queue (owner
    # 2026-12-28). Re-enable by hand clears it.
    circuit_state: Mapped[str] = mapped_column(String(20), default="")
    circuit_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )


class WhatsappQrConversation(Base):
    """One row per (account, peer phone) on the QR channel."""

    __tablename__ = "whatsapp_qr_conversations"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "peer_phone",
            name="uq_whatsapp_qr_conv_account_peer",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("whatsapp_qr_accounts.id"),
        nullable=False,
        index=True,
    )
    peer_phone: Mapped[str] = mapped_column(String(30), nullable=False)
    peer_name: Mapped[str] = mapped_column(String(255), default="")
    unread: Mapped[int] = mapped_column(Integer, default=0)
    # Buyer language code (detected from their messages, else
    # dial-code fallback) — reply-translation target.
    language: Mapped[str] = mapped_column(String(10), default="")
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )


class WhatsappQrMessage(Base):
    __tablename__ = "whatsapp_qr_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("whatsapp_qr_conversations.id"), nullable=False, index=True
    )
    direction: Mapped[str] = mapped_column(String(20), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, default="")
    # Outgoing image (relative path under uploads_dir, served at
    # /uploads/<media_path>); "" for plain text. body_text then
    # holds the caption (may be empty).
    media_path: Mapped[str] = mapped_column(String(500), default="")
    # AI translation cache (incoming): Chinese rendering shown by
    # default, body_text stays the original (folded in the UI).
    body_zh: Mapped[str] = mapped_column(Text, default="")
    # Outgoing: Chinese the operator typed when the sent body_text
    # is its translation into the buyer's language (audit/preview).
    original_body: Mapped[str] = mapped_column(Text, default="")
    # Baileys message id; dedup key scoped to the conversation
    # (the same provider id may appear under two small-number
    # accounts). NULL when the gateway returned no id.
    provider_id: Mapped[str | None] = mapped_column(
        String(255), index=True
    )
    status: Mapped[str] = mapped_column(String(30), default=STATUS_RECEIVED)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, index=True
    )


OUTREACH_PENDING = "pending"      # awaiting human confirmation
OUTREACH_SENT = "sent"
OUTREACH_REPLIED = "replied"
OUTREACH_REJECTED = "rejected"
OUTREACH_FAILED = "failed"
OUTREACH_OPTOUT = "optout"
OUTREACH_INVALID = "invalid"    # number not on WhatsApp (pre-check)


class WhatsappQrOutreach(Base):
    """One acquisition outreach item on a small number.

    Human-confirmation queue: nothing sends until an operator
    approves the exact translated text. No bulk/blast path exists;
    each row is one named company + one phone + one template.
    Company main numbers never participate (blacklist enforced).
    """

    __tablename__ = "whatsapp_qr_outreach"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    account_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("whatsapp_qr_accounts.id"), index=True
    )
    candidate_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("acquisition_candidates.id"), index=True
    )
    company_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("companies.id"), index=True
    )
    company_name: Mapped[str] = mapped_column(String(255), default="")
    peer_phone: Mapped[str] = mapped_column(String(30), nullable=False)
    peer_name: Mapped[str] = mapped_column(String(255), default="")
    template_key: Mapped[str] = mapped_column(String(50), default="")
    body_zh: Mapped[str] = mapped_column(Text, default="")
    body_sent: Mapped[str] = mapped_column(Text, default="")
    language: Mapped[str] = mapped_column(String(10), default="")
    status: Mapped[str] = mapped_column(
        String(20), default=OUTREACH_PENDING, index=True
    )
    error: Mapped[str] = mapped_column(Text, default="")
    opportunity_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("opportunities.id")
    )
    # A/B script variant actually used ("A"/"B", stable split).
    variant: Mapped[str] = mapped_column(String(10), default="")
    product_name: Mapped[str] = mapped_column(String(255), default="")
    # Number pre-check: "" unchecked / "valid" / "invalid" /
    # "unknown" (gateway offline — never blocks enqueue).
    number_check: Mapped[str] = mapped_column(String(20), default="")
    checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Buyer-timezone business window: approve before this UTC
    # time is deferred (night queue), never auto-sent.
    scheduled_after: Mapped[datetime | None] = mapped_column(DateTime)
    buyer_timezone: Mapped[str] = mapped_column(String(60), default="")
    # AI intent grading of the reply: high/medium/low + reason.
    intent_level: Mapped[str] = mapped_column(String(20), default="")
    intent_reason: Mapped[str] = mapped_column(Text, default="")
    intent_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime)
