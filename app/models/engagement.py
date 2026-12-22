"""Batch B/C models: AI draft decision log + saved segments.

Plain varchar/int columns only (no Postgres enums), same convention
as the channel tables. Opt-in/out flags live on Person/Company and
on the WhatsApp/Messenger conversation rows (for unlinked senders).
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

# AI draft decision outcomes
OUTCOME_PENDING = "pending"
OUTCOME_SENT = "sent"
OUTCOME_EDITED = "edited"
OUTCOME_DISCARDED = "discarded"
OUTCOME_INSUFFICIENT = "insufficient"
OUTCOMES = (
    OUTCOME_PENDING, OUTCOME_SENT, OUTCOME_EDITED,
    OUTCOME_DISCARDED, OUTCOME_INSUFFICIENT,
)


class AiDraftLog(Base):
    """One AI draft decision: channel, blocklist hits, KB sources
    cited, similarity, and what staff finally did with it."""

    __tablename__ = "ai_draft_logs"
    __table_args__ = (
        Index("ix_ai_draft_logs_channel_created", "channel", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    channel: Mapped[str] = mapped_column(String(20), default="")
    # Conversation reference, free-form per channel
    # (wa_id / psid / web-chat id / mail message id).
    conversation_ref: Mapped[str] = mapped_column(String(120), default="")
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    # JSON list of blocklist category labels that fired.
    blocked_reasons: Mapped[str] = mapped_column(Text, default="[]")
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    # JSON list of {"title": ..., "similarity": 0.0} KB citations.
    sources_json: Mapped[str] = mapped_column(Text, default="[]")
    similarity: Mapped[float] = mapped_column(Float, default=0.0)
    draft_text: Mapped[str] = mapped_column(Text, default="")
    outcome: Mapped[str] = mapped_column(
        String(20), default=OUTCOME_PENDING, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)


class Segment(Base):
    """Saved customer filter (country/stage/tag/last-contact/channel).

    filters_json keys: country, stage, tag, last_contact_days,
    channel. Empty value = no constraint on that dimension.
    """

    __tablename__ = "segments"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    filters_json: Mapped[str] = mapped_column(Text, default="{}")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )
