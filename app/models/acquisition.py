"""Acquisition models — outbound B2B lead generation (phase 1 pilot).

The acquisition module feeds the existing pipeline; it never owns
follow-up. A lead is imported, linked to a Company + Person +
Opportunity (stage 询盘), and worked by a 3-step email sequence sent
from the dedicated outreach mailbox. Once the buyer replies, the
sequence stops and the opportunity is handled by a human — the
sequence never replies and never sends a 4th step.

Status columns are plain strings (not Postgres enums): the values are
compared as strings in the worker and the UI, and a native enum would
only add a second source of truth (the enum-label-vs-value trap that
bit the WhatsApp unread badge on Postgres).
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
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class LeadStatus:
    """Acquisition lead lifecycle (plain strings, stored as-is)."""

    NEW = "new"
    CONTACTED = "contacted"
    REPLIED = "replied"
    QUALIFIED = "qualified"
    DEAD = "dead"

    ALL = (NEW, CONTACTED, REPLIED, QUALIFIED, DEAD)
    LABELS = {
        NEW: "待联系",
        CONTACTED: "已联系",
        REPLIED: "已回复",
        QUALIFIED: "已确认意向",
        DEAD: "无效",
    }


class SequenceStatus:
    """Outreach sequence state (plain strings, stored as-is)."""

    ACTIVE = "active"
    PAUSED = "paused"
    REPLIED = "replied"
    COMPLETED = "completed"

    ALL = (ACTIVE, PAUSED, REPLIED, COMPLETED)


class AcquisitionLead(Base):
    """One imported prospect company, before or during outreach."""

    __tablename__ = "acquisition_leads"
    __table_args__ = (
        Index("ix_acquisition_leads_status", "status"),
        Index("ix_acquisition_leads_source", "source"),
        Index("ix_acquisition_leads_batch", "batch"),
        Index("ix_acquisition_leads_contact_email", "contact_email"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    country: Mapped[str] = mapped_column(String(100), default="")
    city: Mapped[str] = mapped_column(String(100), default="")
    website: Mapped[str] = mapped_column(String(255), default="")
    # Business type, e.g. distributor, retailer, integrator.
    lead_type: Mapped[str] = mapped_column(String(100), default="")
    # Where the lead came from, e.g. distributor-research, customs-data.
    source: Mapped[str] = mapped_column(String(100), default="")
    lead_score: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(
        String(20), default=LeadStatus.NEW, nullable=False
    )
    contact_name: Mapped[str] = mapped_column(String(255), default="")
    contact_email: Mapped[str] = mapped_column(String(255), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    # Import batch id, e.g. "2026-11-29-01" — every import run gets one.
    batch: Mapped[str] = mapped_column(String(100), default="")
    # CRM records created at import-confirm time (null until confirmed).
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    opportunity_id: Mapped[int | None] = mapped_column(
        ForeignKey("opportunities.id")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    sequence: Mapped["OutreachSequence | None"] = relationship(
        back_populates="lead", uselist=False, cascade="all, delete-orphan"
    )


class OutreachTemplate(Base):
    """One step of the 3-step cold-outreach sequence (English).

    Seeded by ensure_templates() — the migration only creates the
    table, so the wording lives in code and can be edited without a
    migration. Placeholders: {{company_name}}, {{contact_name}}.
    The compliance footer (unsubscribe link + physical address) is
    appended by the sender at send time, never stored here.
    """

    __tablename__ = "outreach_templates"
    __table_args__ = (UniqueConstraint("step", name="uq_outreach_template_step"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # Stable key, e.g. "step1".
    key: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    step: Mapped[int] = mapped_column(Integer, nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    # Days to wait after the PREVIOUS step before sending this one.
    # Step 1 is 0 (send immediately when the sequence starts).
    delay_days: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class OutreachSequence(Base):
    """One lead's progress through the 3-step sequence.

    Exactly one sequence per lead (unique lead_id). `current_step` is
    the NEXT step to send (1-based); when it passes the last template
    the sequence is completed. A sequence never sends a 4th step and
    never replies to a buyer.
    """

    __tablename__ = "outreach_sequences"
    __table_args__ = (UniqueConstraint("lead_id", name="uq_outreach_sequence_lead"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(
        ForeignKey("acquisition_leads.id"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(20), default=SequenceStatus.ACTIVE, nullable=False
    )
    current_step: Mapped[int] = mapped_column(Integer, default=1)
    next_send_at: Mapped[datetime | None] = mapped_column(DateTime)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    lead: Mapped["AcquisitionLead"] = relationship(back_populates="sequence")
    sends: Mapped[list["OutreachSend"]] = relationship(
        back_populates="sequence", cascade="all, delete-orphan"
    )


class OutreachSend(Base):
    """One planned/actual send of one sequence step.

    A row is created when a step becomes due (planned_at set), then
    marked sent (sent_at + message_id) or failed (status + error).
    The message_id links to the sent mail row in `messages`, so every
    outreach mail is traceable in the mail area.
    """

    __tablename__ = "outreach_sends"
    __table_args__ = (
        Index("ix_outreach_sends_sequence", "sequence_id"),
        Index("ix_outreach_sends_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    sequence_id: Mapped[int] = mapped_column(
        ForeignKey("outreach_sequences.id"), nullable=False
    )
    step: Mapped[int] = mapped_column(Integer, nullable=False)
    planned_at: Mapped[datetime | None] = mapped_column(DateTime)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id"))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    sequence: Mapped["OutreachSequence"] = relationship(back_populates="sends")
