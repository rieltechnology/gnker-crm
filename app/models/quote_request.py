"""Reviewed auto-quote （审核报价） models.

QuoteRequest: a website "Get a Quote" submission waiting for owner
review. Status is plain varchar (pending/approved/rejected/quoted),
like the channel tables — no Postgres enums.

PriceTier: owner-maintained quantity-tier prices per product. Empty by
default; until the owner fills it, approved requests NEVER get an
automatic price (holding reply + draft quote instead). Prices are
never invented anywhere in this flow.
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_QUOTED = "quoted"

STATUS_LABELS = {
    STATUS_PENDING: "待审核",
    STATUS_APPROVED: "已批准（待定价）",
    STATUS_REJECTED: "已拒绝",
    STATUS_QUOTED: "已报价",
}


class QuoteRequest(Base):
    __tablename__ = "quote_requests"
    __table_args__ = (
        Index("ix_quote_requests_status_created", "status", "created_at"),
        Index("ix_quote_requests_email", "email"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    opportunity_id: Mapped[int | None] = mapped_column(
        ForeignKey("opportunities.id")
    )
    quote_id: Mapped[int | None] = mapped_column(ForeignKey("quotes.id"))
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"))

    company_name: Mapped[str] = mapped_column(String(255), default="")
    country: Mapped[str] = mapped_column(String(100), default="")
    contact_name: Mapped[str] = mapped_column(String(255), default="")
    email: Mapped[str] = mapped_column(String(255), default="")
    whatsapp: Mapped[str] = mapped_column(String(50), default="")
    product_slug: Mapped[str] = mapped_column(String(255), default="")
    product_name: Mapped[str] = mapped_column(String(255), default="")
    quantity: Mapped[int | None] = mapped_column(Integer)
    customization_notes: Mapped[str] = mapped_column(Text, default="")
    source_page: Mapped[str] = mapped_column(String(500), default="")

    status: Mapped[str] = mapped_column(
        String(20), default=STATUS_PENDING, nullable=False
    )
    # Review hints computed at intake (free-mail, repeat, below MOQ…),
    # one per line. Hints only — never an automatic rejection.
    hints: Mapped[str] = mapped_column(Text, default="")
    review_note: Mapped[str] = mapped_column(Text, default="")
    reviewed_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Delivery bookkeeping so a skipped/failed notice is visible, not silent.
    email_status: Mapped[str] = mapped_column(String(255), default="")
    whatsapp_status: Mapped[str] = mapped_column(String(255), default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    company = relationship("Company")
    person = relationship("Person")
    opportunity = relationship("Opportunity")
    quote = relationship("Quote")
    product = relationship("Product")

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)

    @property
    def hint_list(self) -> list[str]:
        return [h for h in (self.hints or "").splitlines() if h.strip()]

    @property
    def product_label(self) -> str:
        return self.product_name or self.product_slug or "—"


class PriceTier(Base):
    __tablename__ = "price_tiers"
    __table_args__ = (
        Index("ix_price_tiers_product", "product_id", "min_qty"),
        Index("ix_price_tiers_slug", "product_slug", "min_qty"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"))
    # Slug/SKU snapshot so CSV rows can land before/without a catalogue
    # match; lookup checks product_id first, then slug (case-insensitive).
    product_slug: Mapped[str] = mapped_column(String(255), default="")
    product_name: Mapped[str] = mapped_column(String(255), default="")
    min_qty: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    unit_price: Mapped[float] = mapped_column(Numeric(14, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    # OEM add-on note printed on the auto-generated quote remarks.
    oem_note: Mapped[str] = mapped_column(Text, default="")
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    product = relationship("Product")


class ExactModel(Base):
    """Canonical exact-model registry for auto-quote price matching.

    AIO series share one website page slug (Prime Slim 24 and 27 both
    live on ``prime-slim``), so price tiers must key on the EXACT model
    slug (``prime-slim-27``), never the series slug — otherwise a 27"
    request could quote at the 24" price. Seeded with the 19 current
    models; owner-editable in price-table settings. No prices here.
    """

    __tablename__ = "exact_models"
    __table_args__ = (
        UniqueConstraint("site_id", "exact_slug", name="uq_exact_models_site_slug"),
        Index("ix_exact_models_series", "series_slug"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    exact_slug: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), default="")
    series_slug: Mapped[str] = mapped_column(String(255), default="")
    series_name: Mapped[str] = mapped_column(String(255), default="")
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # seed / owner / auto / auto-pending / auto-delisted / owner-inactive
    source: Mapped[str] = mapped_column(String(30), default="seed")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    product = relationship("Product")
