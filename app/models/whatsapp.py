"""WhatsApp Business Platform (Cloud API) models.

Deliberately NOT reusing the mail tables: WhatsApp messages have
their own shape (wa_id, wamid, status machine, templates, media)
and mixing them into `messages` would pollute the mail badge,
folder counts and dedup constraints. `whatsapp_conversations` is
the management layer on top of the messages (assignment, status,
internal note) — one row per (account, customer wa_id).

Credentials: the per-number System User token is stored Fernet
encrypted in `credentials_encrypted` — same mechanism as mail
credentials (app/services/crypto.py). App-level credentials (Verify
Token, App Secret, API version) live in the server .env.
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    Integer,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.mail import MessageDirection


class WhatsappAccount(Base):
    __tablename__ = "whatsapp_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    # CRM-side label, e.g. "GNKER 销售".
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # E.164 digits without "+", e.g. 8618046650018. Unique per account.
    phone_number: Mapped[str] = mapped_column(String(30), nullable=False, unique=True)
    # Display number as Meta reports it, e.g. +86 180 4665 0018.
    display_phone_number: Mapped[str] = mapped_column(String(50), default="")
    # Meta Phone Number ID (routes webhook events to this account).
    phone_number_id: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    # Owning WhatsApp Business Account (WABA) id.
    waba_id: Mapped[str] = mapped_column(String(100), default="")
    # Live display name (Meta verified_name) and its review status.
    display_name: Mapped[str] = mapped_column(String(255), default="")
    name_status: Mapped[str] = mapped_column(String(50), default="")
    # A rename under review (Meta new_display_name / new_name_status).
    new_display_name: Mapped[str] = mapped_column(String(255), default="")
    new_name_status: Mapped[str] = mapped_column(String(50), default="")
    code_verification_status: Mapped[str] = mapped_column(String(50), default="")
    # Number status from Meta, e.g. CONNECTED.
    status: Mapped[str] = mapped_column(String(50), default="")
    # Fernet-encrypted JSON: {"access_token": "<System User token>"}.
    credentials_encrypted: Mapped[str] = mapped_column(Text, default="")
    # Inactive accounts still receive webhook events (logged) but their
    # events are not processed into conversations.
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_sync_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class WhatsappMessage(Base):
    __tablename__ = "whatsapp_messages"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "provider_id", name="uq_whatsapp_message_account_provider"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("whatsapp_accounts.id"), nullable=False
    )
    # Meta message id (wamid.…). Unique per account — the webhook
    # dedup key (Meta delivers at-least-once).
    provider_id: Mapped[str | None] = mapped_column(String(255))
    direction: Mapped[MessageDirection] = mapped_column(
        Enum(MessageDirection), nullable=False
    )
    # Customer wa_id (bare digits, e.g. 8613800000000).
    wa_id: Mapped[str] = mapped_column(String(30), nullable=False, default="")
    # Customer's WhatsApp profile name (contacts[].profile.name).
    customer_name: Mapped[str] = mapped_column(String(255), default="")
    # Text body; for media messages the caption; for template messages
    # the rendered text.
    body_text: Mapped[str] = mapped_column(Text, default="")
    # Chinese translation of an incoming buyer message (reading aid,
    # cached; original stays in body_text and folds in the UI).
    body_zh: Mapped[str] = mapped_column(Text, default="")
    # Chinese original typed by the operator when body_text is the
    # buyer-language translation that was actually sent (audit).
    original_body: Mapped[str] = mapped_column(Text, default="")
    # text / image / document / audio / video / sticker / template /
    # location / contacts / unknown.
    msg_type: Mapped[str] = mapped_column(String(30), default="text")
    media_id: Mapped[str] = mapped_column(String(255), default="")
    media_mime: Mapped[str] = mapped_column(String(100), default="")
    # Local relative path under uploads/, e.g.
    # whatsapp/<account_id>/<wa_id>/<wamid>.jpg
    media_path: Mapped[str] = mapped_column(String(500), default="")
    # Template that was sent (outgoing template messages only).
    template_name: Mapped[str] = mapped_column(String(255), default="")
    template_language: Mapped[str] = mapped_column(String(20), default="")
    # Billing category: service / marketing / utility / authentication.
    category: Mapped[str] = mapped_column(String(30), default="")
    # queued / sent / delivered / read / failed (outgoing);
    # received (incoming).
    status: Mapped[str] = mapped_column(String(30), default="received")
    status_error: Mapped[str] = mapped_column(Text, default="")
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    # Best-guess link to the CRM's own records (matched at intake by
    # phone number; empty when nothing matches).
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    # wamid of the message this one replies to (context.id), if any.
    reply_to_provider_id: Mapped[str] = mapped_column(String(255), default="")
    received_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class WhatsappTemplate(Base):
    __tablename__ = "whatsapp_templates"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "name", "language", name="uq_whatsapp_template_account_name_lang"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("whatsapp_accounts.id"), nullable=False
    )
    meta_template_id: Mapped[str] = mapped_column(String(100), default="")
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    language: Mapped[str] = mapped_column(String(20), nullable=False, default="en_US")
    # MARKETING / UTILITY / AUTHENTICATION.
    category: Mapped[str] = mapped_column(String(30), default="")
    # JSON: the template components (body text with {{n}} variables,
    # header/footer/buttons) as returned by Meta.
    components_json: Mapped[str] = mapped_column(Text, default="[]")
    # APPROVED / PENDING / REJECTED / PAUSED / DISABLED / ...
    status: Mapped[str] = mapped_column(String(50), default="")
    quality_score: Mapped[str] = mapped_column(String(50), default="")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class WhatsappWebhookEvent(Base):
    __tablename__ = "whatsapp_webhook_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("whatsapp_accounts.id")
    )
    # message / status / name_update / template_update / unknown.
    event_type: Mapped[str] = mapped_column(String(50), default="unknown")
    wamid: Mapped[str] = mapped_column(String(255), default="")
    # Raw JSON of the webhook change (the full payload is not stored
    # per event — one row per change, so a burst stays readable).
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    processed: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[str] = mapped_column(Text, default="")
    received_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


# Conversation management status (plain varchar, never a Postgres
# enum — Alembic does not create enum types for new columns and
# SQLite tests would not catch it).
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


class WhatsappConversation(Base):
    """One management row per (account, customer wa_id).

    Created lazily (first inbound message, first outbound send, or
    first opening of the detail page) and backfilled from existing
    messages by the migration. Status auto-transitions: inbound ->
    pending (a done conversation reopens), outbound reply -> a
    pending conversation becomes following. Manual changes are
    allowed any time; the next inbound message still reopens.
    """

    __tablename__ = "whatsapp_conversations"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "wa_id", name="uq_whatsapp_conversation_account_wa"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("whatsapp_accounts.id"), nullable=False
    )
    # Customer wa_id (bare digits, same shape as on messages).
    wa_id: Mapped[str] = mapped_column(String(30), nullable=False)
    # Who owns this conversation in the team; NULL = unassigned.
    assigned_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    # pending / following / done (see constants above).
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=CONVERSATION_STATUS_PENDING
    )
    # Team-only note, never sent to the customer.
    internal_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # STOP/unsubscribe keyword received (batch C): excluded from
    # broadcasts even when no person/company is linked yet.
    opt_out: Mapped[bool] = mapped_column(Boolean, default=False)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_outbound_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Snooze （稍后处理）: future = greyed in lists, expires back to pending.
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime)
    # AI pause after a human replies (zapflow borrow): automation
    # stays silent until this moment so AI never talks over staff.
    ai_paused_until: Mapped[datetime | None] = mapped_column(DateTime)
    # First-touch UTM attribution parsed from a wa.me prefill.
    utm_source: Mapped[str] = mapped_column(String(120), default="")
    utm_medium: Mapped[str] = mapped_column(String(120), default="")
    utm_campaign: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


# Broadcast statuses (plain varchar, never Postgres enums).
BROADCAST_STATUS_DRAFT = "draft"
BROADCAST_STATUS_QUEUED = "queued"
BROADCAST_STATUS_SENDING = "sending"
BROADCAST_STATUS_DONE = "done"
BROADCAST_STATUS_BLOCKED = "blocked"
BROADCAST_STATUS_LABELS = {
    BROADCAST_STATUS_DRAFT: "草稿",
    BROADCAST_STATUS_QUEUED: "排队中",
    BROADCAST_STATUS_SENDING: "发送中",
    BROADCAST_STATUS_DONE: "已完成",
    BROADCAST_STATUS_BLOCKED: "已拦截（护栏）",
}

BROADCAST_RECIPIENT_STATUS_LABELS = {
    "pending": "待发送",
    "sent": "已发送",
    "delivered": "已送达",
    "read": "已读",
    "failed": "失败",
    "skipped": "已跳过",
}


class WhatsappBroadcast(Base):
    """One template broadcast (batch 2) with cost guardrails.

    The template name/language/category are snapshotted at creation
    so later template edits never rewrite what a past broadcast
    meant. estimated_cost_usd is the pre-send estimate (sum of
    per-recipient unit prices, skipped recipients excluded); the
    monthly cap is enforced against estimated unit prices of
    recipients actually sent, so the estimate is also the billing
    basis until Meta's invoice says otherwise.
    """

    __tablename__ = "whatsapp_broadcasts"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("whatsapp_accounts.id"), nullable=False
    )
    template_name: Mapped[str] = mapped_column(String(255), nullable=False)
    template_language: Mapped[str] = mapped_column(String(20), default="en_US")
    # MARKETING / UTILITY / AUTHENTICATION snapshot.
    template_category: Mapped[str] = mapped_column(String(30), default="")
    # JSON list of {{1}}, {{2}}… values, same for every recipient.
    variables_json: Mapped[str] = mapped_column(Text, default="[]")
    # draft / queued / sending / done / blocked.
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=BROADCAST_STATUS_DRAFT
    )
    # Why the guardrails stopped (or would stop) this broadcast.
    blocked_reason: Mapped[str] = mapped_column(Text, default="")
    recipient_count: Mapped[int] = mapped_column(default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)


class WhatsappBroadcastRecipient(Base):
    """One recipient of a broadcast, priced before sending.

    unit_price_usd is the Meta rate-card estimate for this
    recipient's market + template category at creation time;
    skipped recipients (e.g. +1 marketing) carry 0 and the reason
    in `error`. sent_at drives the month-to-date cap accounting.
    """

    __tablename__ = "whatsapp_broadcast_recipients"

    id: Mapped[int] = mapped_column(primary_key=True)
    broadcast_id: Mapped[int] = mapped_column(
        ForeignKey("whatsapp_broadcasts.id"), nullable=False
    )
    wa_id: Mapped[str] = mapped_column(String(30), nullable=False)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    # Matched calling code, e.g. "49"; "" for the Other bucket.
    country_code: Mapped[str] = mapped_column(String(10), default="")
    # Pricing bucket label, e.g. 德国 / 西欧其他 / Other（未单列国家）.
    market_label: Mapped[str] = mapped_column(String(50), default="")
    unit_price_usd: Mapped[float] = mapped_column(Float, default=0.0)
    # pending / sent / delivered / read / failed / skipped.
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    wa_message_id: Mapped[str] = mapped_column(String(255), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
