"""Person model — a contact working at a company."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, String, Integer
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Person(Base):
    __tablename__ = "people"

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
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(255), default="")
    phone: Mapped[str] = mapped_column(String(100), default="")
    # Job title / role, e.g. Purchasing Manager.
    title: Mapped[str] = mapped_column(String(255), default="")

    # Opt-in/out per channel (batch C): True = opted out, excluded
    # from broadcasts/marketing on that channel. STOP keywords set
    # these automatically; staff can toggle in the profile rail.
    whatsapp_opt_out: Mapped[bool] = mapped_column(Boolean, default=False)
    messenger_opt_out: Mapped[bool] = mapped_column(Boolean, default=False)
    email_opt_out: Mapped[bool] = mapped_column(Boolean, default=False)
    opt_out_at: Mapped[datetime | None] = mapped_column(DateTime)
    opt_out_source: Mapped[str] = mapped_column(String(50), default="")
    # First-touch UTM attribution (zapflow borrow): which campaign /
    # channel originally brought this contact in. Filled once from
    # inquiry / quote / web-chat / WhatsApp intake, never overwritten.
    utm_source: Mapped[str] = mapped_column(String(120), default="")
    utm_medium: Mapped[str] = mapped_column(String(120), default="")
    utm_campaign: Mapped[str] = mapped_column(String(120), default="")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    company: Mapped["Company"] = relationship(back_populates="people")
    opportunities: Mapped[list["Opportunity"]] = relationship(
        back_populates="person"
    )
