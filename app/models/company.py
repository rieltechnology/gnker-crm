"""Company model — a customer or prospect organisation."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, String, Text, Integer, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    website: Mapped[str] = mapped_column(String(255), default="")
    country: Mapped[str] = mapped_column(String(100), default="")
    # Free-form business type, e.g. distributor, retailer, OEM buyer.
    type: Mapped[str] = mapped_column(String(100), default="")
    # Where the company came from, e.g. website, trade show, referral.
    source: Mapped[str] = mapped_column(String(100), default="")
    notes: Mapped[str] = mapped_column(Text, default="")

    # Opt-in/out per channel (batch C): True = opted out, excluded
    # from broadcasts/marketing on that channel. STOP keywords set
    # these automatically; staff can toggle in the profile rail.
    whatsapp_opt_out: Mapped[bool] = mapped_column(Boolean, default=False)
    messenger_opt_out: Mapped[bool] = mapped_column(Boolean, default=False)
    email_opt_out: Mapped[bool] = mapped_column(Boolean, default=False)
    opt_out_at: Mapped[datetime | None] = mapped_column(DateTime)
    opt_out_source: Mapped[str] = mapped_column(String(50), default="")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    people: Mapped[list["Person"]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )
    opportunities: Mapped[list["Opportunity"]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )
    timeline_notes: Mapped[list["Note"]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )
