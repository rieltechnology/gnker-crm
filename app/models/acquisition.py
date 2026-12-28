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

import json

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


class CandidateStatus:
    """Review-queue state for a search-mined candidate (plain strings).

    A candidate is only ever a *proposal*: it becomes a lead when a
    human approves it (status -> imported, lead created via the
    phase-1 import path), or it is dropped (status -> rejected).
    Nothing is auto-imported and no mail is ever sent from mining.
    """

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    IMPORTED = "imported"

    ALL = (PENDING, APPROVED, REJECTED, IMPORTED)
    LABELS = {
        PENDING: "待审核",
        APPROVED: "已通过",
        REJECTED: "已丢弃",
        IMPORTED: "已导入",
    }


class CandidateAIFit:
    """Agnes deep-research verdict (plain strings, stored as-is).

    The verdict is a *proposal* for the human reviewer: Agnes only
    judges the fetched page text. It cannot verify email
    deliverability or live stock.
    """

    LIKELY = "likely_distributor"
    UNCLEAR = "unclear"
    NOT_FIT = "not_fit"

    ALL = (LIKELY, UNCLEAR, NOT_FIT)
    LABELS = {
        LIKELY: "可能是分销商",
        UNCLEAR: "不确定",
        NOT_FIT: "不合适",
    }


class AcquisitionCandidate(Base):
    """One company found by the scheduled free web search.

    The dedup key is the normalized domain (lowercase, no www., no
    trailing slash) — enforced in the service layer, not the DB, so a
    re-run after a restart never creates a duplicate row.
    """

    __tablename__ = "acquisition_candidates"
    __table_args__ = (
        Index("ix_acquisition_candidates_status", "status"),
        Index("ix_acquisition_candidates_website", "website"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    website: Mapped[str] = mapped_column(String(255), default="")
    country: Mapped[str] = mapped_column(String(100), default="")
    city: Mapped[str] = mapped_column(String(100), default="")
    # The exact search query that surfaced this candidate.
    source_query: Mapped[str] = mapped_column(String(500), default="")
    # Refined origin, e.g. customs-importyeti (registry key);
    # empty for search-mined candidates.
    source: Mapped[str] = mapped_column(String(100), default="", index=True)
    # Search-result snippet shown to the reviewer.
    snippet: Mapped[str] = mapped_column(Text, default="")
    # Heuristic fit score (keyword signals in title + snippet).
    score: Mapped[int] = mapped_column(Integer, default=0)
    # ICP score 0-100 (app.services.icp): weighted components
    # (category / email / import records / catalogue / size) with a
    # country-tier factor. icp_breakdown is the JSON evidence trail.
    icp_score: Mapped[int] = mapped_column(Integer, default=0)
    icp_breakdown: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(
        String(20), default=CandidateStatus.PENDING, nullable=False
    )
    discovered_at: Mapped[datetime | None] = mapped_column(DateTime)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Starts as "来源：<result url>"; the reviewer may add notes.
    notes: Mapped[str] = mapped_column(Text, default="")
    # Agnes deep research (phase 2): a multi-page crawl verdict.
    # All NULL/empty until a screening succeeds; ai_screened_at
    # stays NULL on failure so a later run retries the candidate.
    ai_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ai_fit: Mapped[str] = mapped_column(String(20), default="")
    ai_reason: Mapped[str] = mapped_column(Text, default="")
    ai_contact_email: Mapped[str] = mapped_column(String(255), default="")
    # Which engine produced the verdict ("agnes" / "deepseek").
    ai_engine: Mapped[str] = mapped_column(String(20), default="")
    # The whole Agnes JSON verdict (fit, score, company_name,
    # country, contact_email, products_found, b2b_signals, evidence,
    # risks, reason) as a JSON string.
    ai_analysis: Mapped[str] = mapped_column(Text, default="")
    ai_pages_checked: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ai_screened_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Buyer segment from AI screening (2026-12-18 broadening):
    # 分销商/批发 / 小零售商 / 进口商 / 其他. Empty until screened.
    buyer_type: Mapped[str] = mapped_column(String(50), default="")
    # Customs enrichment (phase 2): email finding + verification
    # for high-fit candidates only. enrich_status: "" (never
    # enriched), "verified" (Hunter says the address is valid),
    # "unverified" (found on the site, guessed by pattern, or
    # found by Hunter but never verified), "accept_all" (Hunter
    # says the domain accepts every address — flagged, never
    # treated as verified), "failed" (ran, found nothing usable).
    # enrich_source: "site" (crawled from the company's own
    # pages), "hunter" (Hunter Email Finder), "pattern" (role
    # address guess, e.g. info@), "ai" (the screening's
    # ai_contact_email, Hunter-verified). An unverified address is
    # shown to the reviewer only — it is never written into a
    # Person (see mining.approve_candidate).
    enrich_email: Mapped[str] = mapped_column(String(255), default="")
    enrich_status: Mapped[str] = mapped_column(String(20), default="")
    enrich_source: Mapped[str] = mapped_column(String(50), default="")
    enrich_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    # JSON blob: sources, Hunter score/status, public LinkedIn
    # links found by search, errors.
    enrich_notes: Mapped[str] = mapped_column(Text, default="")
    # Screening retry state (2026-12-18): a candidate whose site
    # fetch keeps failing (anti-bot block, dead host) must not
    # stall the queue head. screen_attempts counts fetch failures;
    # screen_next_retry_at defers the next attempt (backoff);
    # screen_blocked_reason is set once attempts are exhausted —
    # the candidate stays reviewable by hand but leaves the
    # automatic screening rotation until a human rescreens it.
    screen_attempts: Mapped[int] = mapped_column(Integer, default=0)
    screen_next_retry_at: Mapped[datetime | None] = mapped_column(DateTime)
    screen_blocked_reason: Mapped[str] = mapped_column(String(255), default="")
    # Per-company tailored first outreach email (2026-12-18),
    # drafted during research before approval. Carried onto the
    # lead at approval time; empty means "use the step-1 template".
    custom_subject: Mapped[str] = mapped_column(String(500), default="")
    custom_body: Mapped[str] = mapped_column(Text, default="")
    # WhatsApp number harvested from the candidate's own website
    # (wa.me / api.whatsapp.com links only — never guessed).
    # whatsapp_source: "website" found, "website_none" checked
    # and none published, "" not checked yet.
    whatsapp_phone: Mapped[str] = mapped_column(String(30), default="")
    whatsapp_source: Mapped[str] = mapped_column(String(50), default="")
    whatsapp_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    # Ecosystem bridge (batch4): the company / opportunity created
    # when this candidate was approved, so the card and the approval
    # result can link straight to the deal. Null for pending rows
    # and for approvals that predate the column (the card then
    # falls back to the lead lookup by batch/company name).
    company_id: Mapped[int | None] = mapped_column(
        ForeignKey("companies.id"), nullable=True, index=True
    )
    opportunity_id: Mapped[int | None] = mapped_column(
        ForeignKey("opportunities.id"), nullable=True, index=True
    )

    @property
    def ai_analysis_parsed(self) -> dict:
        """The stored Agnes verdict as a dict ({} when absent or
        unparsable) — used by the review page template."""
        try:
            data = json.loads(self.ai_analysis or "")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @property
    def icp_breakdown_parsed(self) -> dict:
        """The ICP score breakdown as a dict ({} when absent) — used
        by the review page template."""
        try:
            data = json.loads(self.icp_breakdown or "")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @property
    def enrich_notes_parsed(self) -> dict:
        """The stored enrichment notes as a dict ({} when absent or
        unparsable) — used by the review page template."""
        try:
            data = json.loads(self.enrich_notes or "")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}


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
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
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
    # Set when a sequence send to contact_email bounced
    # (2026-12-18): the address is treated as dead — sequences
    # pause and never send to it again until a human fixes the
    # address and clears the flag.
    email_invalid: Mapped[bool] = mapped_column(Boolean, default=False)
    # Per-lead tailored first outreach email (2026-12-18): when
    # both are set, step 1 sends this instead of the shared
    # template. Empty = use the template.
    custom_subject: Mapped[str] = mapped_column(String(500), default="")
    custom_body: Mapped[str] = mapped_column(Text, default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    # Import batch id, e.g. "2026-11-29-01" — every import run gets one.
    batch: Mapped[str] = mapped_column(String(100), default="")
    # Outreach wave (2026-12-18): 首波 / 第二波 / 待定. Defaults
    # to 待定 so wave assignment is always an explicit decision.
    wave: Mapped[str] = mapped_column(String(20), default="待定")
    # Engagement temperature (funnel batch): hot/warm/cold computed
    # from opens/replies by app.services.funnel; "" = not computed.
    temperature: Mapped[str] = mapped_column(String(10), default="", index=True)
    temp_score: Mapped[int] = mapped_column(Integer, default=0)
    last_engaged_at: Mapped[datetime | None] = mapped_column(DateTime)
    # A/B subject variant assigned at first send ("a"/"b").
    ab_variant: Mapped[str] = mapped_column(String(1), default="")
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
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    # Stable key, e.g. "step1".
    key: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    step: Mapped[int] = mapped_column(Integer, nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    # A/B test alternative subject (funnel batch); empty = no test,
    # every lead gets subject (variant A).
    subject_b: Mapped[str] = mapped_column(String(500), default="")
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
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    lead_id: Mapped[int] = mapped_column(
        ForeignKey("acquisition_leads.id"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(20), default=SequenceStatus.ACTIVE, nullable=False
    )
    # Why the sequence is paused when the pause was automatic
    # (2026-12-18): "bounce" after a delivery failure. Empty for
    # human pauses and for sequences that never paused.
    pause_reason: Mapped[str] = mapped_column(String(100), default="")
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
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    sequence_id: Mapped[int] = mapped_column(
        ForeignKey("outreach_sequences.id"), nullable=False
    )
    step: Mapped[int] = mapped_column(Integer, nullable=False)
    planned_at: Mapped[datetime | None] = mapped_column(DateTime)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id"))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    # Set when a delivery-status notification for this send was
    # matched in synced mail (2026-12-18); status becomes
    # "bounced" and the sequence pauses. Null = no bounce seen.
    bounced_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Subject variant actually sent ("a"/"b", funnel batch).
    ab_variant: Mapped[str] = mapped_column(String(1), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    sequence: Mapped["OutreachSequence"] = relationship(back_populates="sends")


class CustomsSourceState(Base):
    """Pull bookkeeping for one free customs data source (registry
    definitions live in app.services.customs_sources). Passwords
    never land here — account_status is a label only."""

    __tablename__ = "customs_source_states"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    source_key: Mapped[str] = mapped_column(
        String(50), unique=True, nullable=False, index=True
    )
    account_status: Mapped[str] = mapped_column(String(100), default="")
    last_pulled_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_output_count: Mapped[int] = mapped_column(Integer, default=0)
    total_output: Mapped[int] = mapped_column(Integer, default=0)
    last_summary: Mapped[str] = mapped_column(Text, default="")
