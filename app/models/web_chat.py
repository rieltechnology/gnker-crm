"""Website live-chat conversations and messages (self-built chat).

Visitors on gnker.com chat through a small widget served by this app;
conversations land in the workbench inbox (/web-chat). An AI assistant
answers first (see app/services/web_chat.py); a human reply or an AI
handoff stops the auto-replies for that conversation.

``status``/``sender`` are plain strings, not Postgres enums, so adding
a future value never needs an enum-type migration (the linksite
incident: Alembic does not create enum types for op.add_column).

The visitor is identified only by an opaque token kept in the
browser's localStorage. No raw visitor IP is stored — only a SHA-256
hash, used for rate limiting and abuse triage, never displayed.
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# conversation status values
STATUS_OPEN = "open"
STATUS_CLOSED = "closed"

# management status values (console tabs, same vocabulary as
# WhatsApp/Messenger): pending=待回复 following=跟进中 done=已完结
MGMT_PENDING = "pending"
MGMT_FOLLOWING = "following"
MGMT_DONE = "done"
MGMT_STATUSES = (MGMT_PENDING, MGMT_FOLLOWING, MGMT_DONE)
MGMT_LABELS = {MGMT_PENDING: "待回复", MGMT_FOLLOWING: "跟进中", MGMT_DONE: "已完结"}

# message sender values
SENDER_VISITOR = "visitor"
SENDER_AI = "ai"
SENDER_AGENT = "agent"
SENDER_SYSTEM = "system"


class WebChatConversation(Base):
    __tablename__ = "web_chat_conversations"
    __table_args__ = (
        Index("ix_web_chat_conv_token", "visitor_token", unique=True),
        Index("ix_web_chat_conv_status_last", "status", "last_message_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    # Opaque visitor token (secrets.token_urlsafe). The widget keeps
    # it in localStorage so a returning visitor resumes the thread.
    visitor_token: Mapped[str] = mapped_column(String(80), nullable=False)
    # Page the visitor first opened the chat from (full URL, truncated).
    source_page: Mapped[str] = mapped_column(String(500), default="")
    # Browser language tag, e.g. "en-US" (truncated, may be empty).
    language: Mapped[str] = mapped_column(String(20), default="")
    # Visitor source country at session start (Cloudflare
    # CF-IPCountry header or offline GeoIP when configured).
    # Empty = unknown, never guessed; old sessions stay empty.
    visitor_country_code: Mapped[str] = mapped_column(String(2), default="")
    visitor_country: Mapped[str] = mapped_column(String(100), default="")
    status: Mapped[str] = mapped_column(
        String(20), default=STATUS_OPEN, nullable=False
    )
    # True once the conversation needs / has a human: AI handed off,
    # or an agent replied. AI auto-reply stops from then on.
    needs_human: Mapped[bool] = mapped_column(Boolean, default=False)
    # Visitor email, left voluntarily (offline follow-up). Empty until
    # the visitor submits it through the widget.
    visitor_email: Mapped[str] = mapped_column(String(255), default="")
    # SHA-256 hex of the visitor IP — rate limiting only, never shown.
    ip_hash: Mapped[str] = mapped_column(String(64), default="")
    # Console management (2026-12-22): tab status, assignee, note.
    mgmt_status: Mapped[str] = mapped_column(
        String(20), default=MGMT_PENDING, nullable=False
    )
    assigned_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id")
    )
    internal_note: Mapped[str] = mapped_column(Text, default="")
    # Identity merge: set when the visitor leaves an email (matched
    # or created person/company) or staff link manually.
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    company_id: Mapped[int | None] = mapped_column(
        ForeignKey("companies.id")
    )
    # Lead grading: email + MOQ/price/quantity intent.
    high_intent: Mapped[bool] = mapped_column(Boolean, default=False)
    # Offline email continuity: opt-out + per-day send counter.
    email_opt_out: Mapped[bool] = mapped_column(Boolean, default=False)
    offline_emails_today: Mapped[int] = mapped_column(Integer, default=0)
    offline_email_date: Mapped[str] = mapped_column(String(10), default="")
    last_visitor_at: Mapped[datetime | None] = mapped_column(DateTime)
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime)
    # First-touch UTM attribution from the landing page URL.
    utm_source: Mapped[str] = mapped_column(String(120), default="")
    utm_medium: Mapped[str] = mapped_column(String(120), default="")
    utm_campaign: Mapped[str] = mapped_column(String(120), default="")
    summary_sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )
    last_message_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )

    messages: Mapped[list["WebChatMessage"]] = relationship(
        "WebChatMessage",
        back_populates="conversation",
        order_by="WebChatMessage.id",
        cascade="all, delete-orphan",
    )

    @property
    def is_open(self) -> bool:
        return self.status == STATUS_OPEN


class WebChatMessage(Base):
    __tablename__ = "web_chat_messages"
    __table_args__ = (
        Index("ix_web_chat_msg_conv_id", "conversation_id", "id"),
        Index("ix_web_chat_msg_unread", "sender", "is_read"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("web_chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    sender: Mapped[str] = mapped_column(String(20), nullable=False)
    body: Mapped[str] = mapped_column(Text, default="")
    # For visitor messages: read by an agent in the workbench.
    # For ai/agent/system messages: delivered to the widget (the
    # widget polls; this flag is informational only).
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    # Cached Chinese translation for the workbench inbox (visitor /
    # AI messages); empty until first translated. The visitor always
    # sees `body`, never this.
    body_zh: Mapped[str] = mapped_column(Text, default="")
    # Agent replies written in Chinese and auto-translated before
    # sending keep the Chinese original here; `body` is what the
    # visitor actually received.
    original_body: Mapped[str] = mapped_column(Text, default="")
    translated_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )

    conversation: Mapped["WebChatConversation"] = relationship(
        "WebChatConversation", back_populates="messages"
    )
