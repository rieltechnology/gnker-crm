"""Quote model — a quotation issued for an opportunity."""

from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# Quote lifecycle (workbench batch4). Stored states are the ones a
# human / the sender sets; "expired" is never stored — it is derived
# from valid_until so it can never go stale. "viewed" is stored when
# the share link is opened after sending, and also derived from
# view_count for quotes sent before the status column existed.
QUOTE_STATUSES = ("draft", "sent", "viewed", "accepted", "rejected")
QUOTE_STATUS_LABELS = {
    "draft": "草稿",
    "sent": "已发送",
    "viewed": "已查看",
    "accepted": "已接受",
    "rejected": "已拒绝",
    "expired": "已过期",
}
# Allowed manual transitions (expired is derived, never a target).
QUOTE_STATUS_TRANSITIONS = {
    "draft": ("sent",),
    "sent": ("viewed", "accepted", "rejected", "draft"),
    "viewed": ("accepted", "rejected", "sent"),
    "accepted": ("sent",),
    "rejected": ("draft", "sent"),
}


class Quote(Base):
    __tablename__ = "quotes"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    # Optional: a quote may be opened without an opportunity (e.g. a
    # walk-in / direct quote); the form leaves it blank, the detail
    # page and PDF hide the buyer block instead of showing "—".
    opportunity_id: Mapped[int | None] = mapped_column(
        ForeignKey("opportunities.id"), nullable=True, index=True
    )
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    # Human-readable quote number, e.g. RL-2026-001.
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
    # ---- Dual-template quotation (2026-11-29) ----
    # "A" = standard B2B bulk/wholesale, "B" = light customisation /
    # small order / sample. Anything else renders as A.
    template: Mapped[str] = mapped_column(String(10), default="A")
    lead_time: Mapped[str] = mapped_column(String(100), default="")
    port_of_loading: Mapped[str] = mapped_column(String(100), default="")
    destination_port: Mapped[str] = mapped_column(String(100), default="")
    shipping_method: Mapped[str] = mapped_column(String(100), default="")
    order_type: Mapped[str] = mapped_column(String(100), default="")
    # Cost-summary adjustments; None/0 rows are hidden on the PDF.
    setup_fee: Mapped[float | None] = mapped_column(Numeric(14, 2))
    discount: Mapped[float | None] = mapped_column(Numeric(14, 2))
    freight: Mapped[float | None] = mapped_column(Numeric(14, 2))
    # Order-specific remarks printed above the terms block.
    remarks: Mapped[str] = mapped_column(Text, default="")
    # Per-order terms override (one clause per line); empty = template
    # default terms.
    terms_override: Mapped[str] = mapped_column(Text, default="")
    # Buyer address, filled per order (companies carry no address
    # field). Printed as the Address row of the PDF buyer block;
    # empty = the row is hidden.
    buyer_address: Mapped[str] = mapped_column(Text, default="")
    # Template A only: show the thumbnail column when images exist.
    show_images: Mapped[bool] = mapped_column(Boolean, default=False)
    # Packing summary (shown only when filled).
    total_cartons: Mapped[int | None] = mapped_column(Integer)
    total_gw_kg: Mapped[float | None] = mapped_column(Numeric(14, 2))
    total_volume_cbm: Mapped[float | None] = mapped_column(Numeric(14, 3))
    # Funnel batch: customer quote-view tracking via share link
    # /q/<view_token> (token generated lazily, never sequential).
    view_token: Mapped[str] = mapped_column(String(64), default="", index=True)
    view_count: Mapped[int] = mapped_column(Integer, default=0)
    first_viewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_viewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Lifecycle status (batch4): draft/sent/viewed/accepted/rejected.
    # Legacy rows backfilled viewed (share link opened) or draft —
    # sending was never recorded before, so a legacy "draft" may in
    # fact have been sent; the UI says so and lets staff correct it.
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    status_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    opportunity: Mapped["Opportunity | None"] = relationship(back_populates="quotes")
    lines: Mapped[list["QuoteLineItem"]] = relationship(
        back_populates="quote", cascade="all, delete-orphan"
    )

    @property
    def effective_status(self) -> str:
        """Display/filter status. Expired is derived honestly: only a
        quote that was actually sent (sent/viewed) can expire — a
        draft past its valid_until is still a draft. A sent quote
        whose share link was opened counts as viewed even if the
        stored status was never advanced (legacy rows)."""
        status = self.status if self.status in QUOTE_STATUSES else "draft"
        if status in ("sent", "viewed"):
            if self.valid_until and self.valid_until < date.today():
                return "expired"
            if status == "sent" and (self.view_count or 0) > 0:
                return "viewed"
        return status

    @property
    def status_label(self) -> str:
        return QUOTE_STATUS_LABELS[self.effective_status]

    @property
    def total(self) -> float | None:
        """Quote total: the line-item sum when lines exist, else the header
        amount. Returns None when neither is available."""
        if self.lines:
            return float(sum(float(line.amount or 0) for line in self.lines))
        return float(self.amount) if self.amount is not None else None

    @property
    def subtotal(self) -> float | None:
        """Line-item subtotal (same as total: the pre-adjustment sum)."""
        return self.total

    @property
    def grand_total(self) -> float | None:
        """Subtotal + setup fee - discount + freight. None when there is
        no subtotal to adjust."""
        base = self.total
        if base is None:
            return None
        total = float(base)
        if self.setup_fee:
            total += float(self.setup_fee)
        if self.discount:
            total -= float(self.discount)
        if self.freight:
            total += float(self.freight)
        return total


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
    # ---- Dual-template quotation (2026-11-29) ----
    unit: Mapped[str] = mapped_column(String(20), default="")
    hs_code: Mapped[str] = mapped_column(String(30), default="")
    # SKU / model for this line, handwritten when the row is manual
    # (no product picked). When empty, the PDF falls back to the
    # linked product's SKU; the stored value stays the handwritten one.
    sku: Mapped[str] = mapped_column(String(100), default="")
    # Per-carton packing info, e.g. "20 pcs/ctn, 12 kg/ctn".
    packing: Mapped[str] = mapped_column(String(500), default="")
    # Product image: local file path, uploads-relative path, or URL.
    image: Mapped[str] = mapped_column(String(500), default="")
    # Customisation details for template B (material / colour / size /
    # logo process / packaging), one detail per line.
    customization: Mapped[str] = mapped_column(Text, default="")

    quote: Mapped["Quote"] = relationship(back_populates="lines")
    product: Mapped["Product | None"] = relationship()
