"""Opportunity model — one sales deal in the pipeline."""

import enum
from datetime import date, datetime

from sqlalchemy import Date, DateTime, Enum, ForeignKey, Index, Numeric, String, Text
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


class Opportunity(Base):
    __tablename__ = "opportunities"
    __table_args__ = (
        # Stuck-deal scans filter open stages by updated_at.
        Index("ix_opportunities_stage_updated", "stage", "updated_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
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
    expected_close_date: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str] = mapped_column(Text, default="")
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
