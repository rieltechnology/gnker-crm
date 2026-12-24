"""Facebook Messenger (Page inbox) models.

Mirrors the WhatsApp tables: a Page account with Fernet-encrypted
credentials, one management conversation per (account, PSID), the
messages themselves, and the raw webhook events. All status /
direction columns are plain varchar — never Postgres enums (Alembic
does not create enum types for new columns and SQLite tests would
not catch it; see the WhatsApp batch-1 incident).

The Page access token is stored Fernet-encrypted in
`credentials_encrypted` — same mechanism as WhatsApp/mail
credentials (app/services/crypto.py). The webhook verify token and
the Meta App Secret live in app_settings (the secret is shared with
WhatsApp: same Meta app).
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

# Conversation management status — same vocabulary as WhatsApp.
CONVERSATION_STATUS_PENDING = "pending"
CONVERSATION_STATUS_FOLLOWING = "following"
CONVERSATION_STATUS_DONE = "done"
CONVERSATION_STATUSES = (
    CONVERSATION_STATUS_PENDING,
    CONVERSATION_STATUS_FOLLOWING,
    CONVERSATION_STATUS_DONE,
)
CONVERSATION_STATUS_LABELS = {
    CONVERSATION_STATUS_PENDING: "待回复",
    CONVERSATION_STATUS_FOLLOWING: "跟进中",
    CONVERSATION_STATUS_DONE: "已完结",
}

# Message direction (plain varchar).
DIRECTION_INCOMING = "incoming"
DIRECTION_OUTGOING = "outgoing"


class MessengerAccount(Base):
    """One Facebook Page wired into the workbench."""

    __tablename__ = "messenger_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    # Meta Page ID (routes webhook events to this account; the
    # webhook's entry[].id is the Page id).
    page_id: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    # Page display name, e.g. "Gnker". Refreshed by the connection
    # test; the admin-typed label wins until then.
    page_name: Mapped[str] = mapped_column(String(255), default="")
    # Fernet-encrypted JSON: {"access_token": "<Page access token>"}.
    credentials_encrypted: Mapped[str] = mapped_column(Text, default="")
    # Inactive accounts still log webhook events but their events
    # are not processed into conversations.
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_sync_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class MessengerConversation(Base):
    """One management row per (account, customer PSID).

    Status auto-transitions mirror WhatsApp: inbound -> pending
    (a done conversation reopens), our reply -> pending becomes
    following. unread_count is maintained on the row (the sidebar
    badge sums it) and cleared when the conversation is opened.
    """

    __tablename__ = "messenger_conversations"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "psid", name="uq_messenger_conversation_account_psid"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("messenger_accounts.id"), nullable=False
    )
    # Page-scoped user id of the customer (Meta PSID).
    psid: Mapped[str] = mapped_column(String(100), nullable=False)
    # Customer display name when known (webhook does not carry it;
    # filled from the linked person or left blank).
    customer_name: Mapped[str] = mapped_column(String(255), default="")
    # pending / following / done (see constants above).
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=CONVERSATION_STATUS_PENDING
    )
    # Who owns this conversation in the team; NULL = unassigned.
    assigned_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    # Team-only note, never sent to the customer.
    internal_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    unread_count: Mapped[int] = mapped_column(Integer, default=0)
    # STOP/unsubscribe keyword received (batch C).
    opt_out: Mapped[bool] = mapped_column(Boolean, default=False)
    # Best-guess link to the CRM's own records (manual link form;
    # Messenger carries no phone/email to match on).
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_outbound_at: Mapped[datetime | None] = mapped_column(DateTime)
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class MessengerMessage(Base):
    __tablename__ = "messenger_messages"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "mid", name="uq_messenger_message_account_mid"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("messenger_accounts.id"), nullable=False
    )
    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("messenger_conversations.id")
    )
    # Meta message id (mid.…). Unique per account — the webhook
    # dedup key (Meta delivers at-least-once). NULL only for a
    # locally recorded send whose response carried no id.
    mid: Mapped[str | None] = mapped_column(String(255))
    # incoming / outgoing (plain varchar, see constants above).
    direction: Mapped[str] = mapped_column(String(20), nullable=False)
    # Customer PSID (same on both directions).
    psid: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    body_text: Mapped[str] = mapped_column(Text, default="")
    # JSON list of attachment descriptors as delivered by Meta
    # ([{"type": "image", "payload": {"url": …}}, …]); "[]" when none.
    attachments_json: Mapped[str] = mapped_column(Text, default="[]")
    # True for echoes: messages the Page itself sent (e.g. from the
    # Facebook app / Business Suite), delivered back via webhook.
    # They are page-sent, never customer messages.
    is_echo: Mapped[bool] = mapped_column(Boolean, default=False)
    # sent / delivered / read / failed (outgoing); received (incoming).
    status: Mapped[str] = mapped_column(String(30), default="received")
    status_error: Mapped[str] = mapped_column(Text, default="")
    # Delivery/read receipt flags (outgoing only).
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime)
    read_at: Mapped[datetime | None] = mapped_column(DateTime)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    # Meta event timestamp (naive UTC); created_at is local intake.
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class MessengerWebhookEvent(Base):
    __tablename__ = "messenger_webhook_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("messenger_accounts.id")
    )
    # message / echo / delivery / read / postback / unknown.
    event_type: Mapped[str] = mapped_column(String(50), default="unknown")
    mid: Mapped[str] = mapped_column(String(255), default="")
    # Raw JSON of the single messaging event (one row per event, so
    # a burst stays readable — same pattern as WhatsApp).
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    processed: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[str] = mapped_column(Text, default="")
    received_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
