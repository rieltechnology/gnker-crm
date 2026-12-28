"""Opportunity model — one sales deal in the pipeline."""

import enum
from datetime import date, datetime

from sqlalchemy import Date, DateTime, Enum, ForeignKey, Index, Numeric, String, Text, Integer
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class OpportunityStage(str, enum.Enum):
    """Pipeline stages, in order from first contact to close."""

    INQUIRY = "询盘"
    CONFIRMED = "已确认"
    QUOTE_SENT = "报价已发"
    SAMPLE_SENT = "样品已发"
    NEGOTIATION = "谈判"
    WON = "成交"
    LOST = "丢单"


# Suggested source values for the opportunity form. The column stays
# free text so a one-off channel never needs a migration.
OPPORTUNITY_SOURCES = [
    "网站询盘",
    "邮件",
    "WhatsApp",
    "Messenger",
    "TradeKey",
    "开发信",
    "B2B平台",
    "展会",
    "转介绍",
    "其他",
]


class Opportunity(Base):
    __tablename__ = "opportunities"
    __table_args__ = (
        # Stuck-deal scans filter open stages by updated_at.
        Index("ix_opportunities_stage_updated", "stage", "updated_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    stage: Mapped[OpportunityStage] = mapped_column(
        Enum(OpportunityStage), default=OpportunityStage.INQUIRY, nullable=False
    )
    amount: Mapped[float | None] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    probability: Mapped[int] = mapped_column(default=0)
    # Where the deal came from （网站询盘 / TradeKey / 开发信 / ...).
    # Free text capped by the form's option list; "" = not recorded.
    source: Mapped[str] = mapped_column(String(50), default="")
    expected_close_date: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str] = mapped_column(Text, default="")
    # Funnel batch: lost-reason capture + stage timing for SLA /
    # stall rules / win prediction. lost_reason is required by the
    # UI when moving to 丢单 (价格/交期/无回复/竞品/其他 + free text).
    lost_reason: Mapped[str] = mapped_column(String(100), default="")
    stage_changed_at: Mapped[datetime | None] = mapped_column(DateTime)
    won_at: Mapped[datetime | None] = mapped_column(DateTime)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    company: Mapped["Company"] = relationship(back_populates="opportunities")
    person: Mapped["Person | None"] = relationship(back_populates="opportunities")
    quotes: Mapped[list["Quote"]] = relationship(
        back_populates="opportunity", cascade="all, delete-orphan"
    )
    samples: Mapped[list["Sample"]] = relationship(
        back_populates="opportunity", cascade="all, delete-orphan"
    )
