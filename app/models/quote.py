"""Quote model — a quotation issued for an opportunity."""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Quote(Base):
    __tablename__ = "quotes"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Optional: a quote may be opened without an opportunity (e.g. a
    # walk-in / direct quote); the form leaves it blank, the detail
    # page and PDF show "—" for the missing opportunity / customer.
    opportunity_id: Mapped[int | None] = mapped_column(
        ForeignKey("opportunities.id"), nullable=True
    )
    # Human-readable quote number, e.g. Q-2026-001.
    quote_number: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    # Header amount, used when the quote has no line items.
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
    # Free-form remarks printed on the quote PDF.
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    opportunity: Mapped["Opportunity | None"] = relationship(back_populates="quotes")
    lines: Mapped[list["QuoteLineItem"]] = relationship(
        back_populates="quote", cascade="all, delete-orphan"
    )

    @property
    def total(self) -> float | None:
        """Quote total: the line-item sum when lines exist, else the header
        amount. Returns None when neither is available."""
        if self.lines:
            return float(sum(float(line.amount or 0) for line in self.lines))
        return float(self.amount) if self.amount is not None else None


class QuoteLineItem(Base):
    """One priced line on a quote — a product or a manual row."""

    __tablename__ = "quote_line_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    quote_id: Mapped[int] = mapped_column(
        ForeignKey("quotes.id"), nullable=False
    )
    # Optional link into the product catalogue; null = manual row.
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"))
    description: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    quantity: Mapped[int] = mapped_column(default=1)
    unit_price: Mapped[float | None] = mapped_column(Numeric(14, 2))
    # Stored line amount (quantity x unit_price), kept in sync on write.
    amount: Mapped[float | None] = mapped_column(Numeric(14, 2))

    quote: Mapped["Quote"] = relationship(back_populates="lines")
    product: Mapped["Product | None"] = relationship()
