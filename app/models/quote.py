"""Quote model — a quotation issued for an opportunity."""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Quote(Base):
    __tablename__ = "quotes"

    id: Mapped[int] = mapped_column(primary_key=True)
    opportunity_id: Mapped[int] = mapped_column(
        ForeignKey("opportunities.id"), nullable=False
    )
    # Human-readable quote number, e.g. Q-2026-001.
    quote_number: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    amount: Mapped[float | None] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    valid_until: Mapped[date | None] = mapped_column(Date)
    # Incoterms, e.g. EXW, FOB, CIF, DDP, DAP.
    incoterms: Mapped[str] = mapped_column(String(10), default="")
    moq: Mapped[int | None] = mapped_column()
    # Payment terms, e.g. T/T, L/C, PayPal.
    payment_terms: Mapped[str] = mapped_column(String(100), default="")
    # Link or path to the generated quote file, if any.
    file_url: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    opportunity: Mapped["Opportunity"] = relationship(back_populates="quotes")
