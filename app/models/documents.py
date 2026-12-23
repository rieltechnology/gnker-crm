"""Proforma invoices and sales contracts generated from quotes.

A Proforma Invoice (PI) and a Sales Contract are both **frozen
snapshots**: at generation time the quote's buyer, lines, commercial
terms, amounts and (for the PI) bank details are copied into the
``snapshot`` JSON column, and the PDF renders from that snapshot —
never from the live quote. Editing or deleting the quote afterwards
does not change an already-issued PI or contract.

Numbers are allocated per calendar year from ``DocSequence``:
``PI-2026-001`` for proforma invoices and ``GNKER-2026-001`` for
sales contracts. Allocation takes the sequence row with SELECT ...
FOR UPDATE inside the same transaction that inserts the document, so
two concurrent generates never get the same number; the number
column's unique constraint is the backstop (the service retries on
IntegrityError).
"""

import json
from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class DocSequence(Base):
    """Per-year running number for a document kind ("PI" / "CONTRACT")."""

    __tablename__ = "document_sequences"

    kind: Mapped[str] = mapped_column(String(20), primary_key=True)
    year: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_no: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class ProformaInvoice(Base):
    """A proforma invoice issued from a confirmed quote (frozen snapshot)."""

    __tablename__ = "proforma_invoices"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    pi_number: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    quote_id: Mapped[int | None] = mapped_column(
        ForeignKey("quotes.id"), nullable=True
    )
    opportunity_id: Mapped[int | None] = mapped_column(
        ForeignKey("opportunities.id"), nullable=True
    )
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    # Frozen snapshot (see module docstring): buyer, lines, commercial
    # terms, amounts, seller and bank details at generation time.
    snapshot: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    @property
    def data(self) -> dict:
        try:
            return json.loads(self.snapshot or "{}")
        except ValueError:
            return {}


class SalesContract(Base):
    """A bilingual sales contract issued from a confirmed quote (frozen snapshot)."""

    __tablename__ = "sales_contracts"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    contract_number: Mapped[str] = mapped_column(
        String(50), nullable=False, unique=True
    )
    quote_id: Mapped[int | None] = mapped_column(
        ForeignKey("quotes.id"), nullable=True
    )
    opportunity_id: Mapped[int | None] = mapped_column(
        ForeignKey("opportunities.id"), nullable=True
    )
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    # Signing date: defaults to the day the contract is generated;
    # editable at generation time.
    sign_date: Mapped[date | None] = mapped_column(Date)
    # Frozen snapshot: seller + buyer + lines + commercial terms +
    # the clause list (see app/services/contract_pdf.py).
    snapshot: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    @property
    def data(self) -> dict:
        try:
            return json.loads(self.snapshot or "{}")
        except ValueError:
            return {}
