"""Sourcing models — find a supplier for a product listed elsewhere.

Workflow: a product is spotted on a marketplace (Walmart, Amazon, eBay,
AliExpress, …) and its link is pasted in. The team then reverse-image-searches
the product photo to find supplier listings on 1688, Pinduoduo, Taobao, …
— the best supplier link is recorded, so that later, when an order comes in,
the buyer looks the product up by SKU and immediately finds the purchase link.

There is no public API that reliably auto-matches a product photo across
these marketplaces, so this module deliberately does NOT pretend to do that:
it opens the reverse-image search pages for the user and records the links
the user pastes back. Anything marked "best" was chosen by a human.
"""

import enum
import json
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Numeric,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class SourcingStatus(str, enum.Enum):
    """Where a sourcing item is in the find-a-supplier workflow."""

    PENDING = "待找货源"
    FOUND = "已找到"
    CONFIRMED = "已确认"
    DELISTED = "已下架"


class SourcingItem(Base):
    __tablename__ = "sourcing_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Internal SKU, unique — the key used to look the purchase link up later.
    sku: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(500), default="")

    # Where the product was spotted (the sales side).
    source_platform: Mapped[str] = mapped_column(String(50), default="")
    source_url: Mapped[str] = mapped_column(String(1000), default="")
    source_price: Mapped[float | None] = mapped_column(Numeric(14, 2))
    source_currency: Mapped[str] = mapped_column(String(3), default="USD")
    # Product images, stored as a JSON array of URLs in a Text column.
    image_urls: Mapped[str] = mapped_column(Text, default="[]")

    # Editable product data for platform export (phase 4). All blank by
    # default — the export flow asks the user to fill what is missing
    # instead of inventing values.
    description: Mapped[str] = mapped_column(Text, default="")
    brand: Mapped[str] = mapped_column(String(200), default="")
    category: Mapped[str] = mapped_column(String(200), default="")
    gtin: Mapped[str] = mapped_column(String(50), default="")
    weight_kg: Mapped[float | None] = mapped_column(Numeric(10, 3))
    length_cm: Mapped[float | None] = mapped_column(Numeric(10, 2))
    width_cm: Mapped[float | None] = mapped_column(Numeric(10, 2))
    height_cm: Mapped[float | None] = mapped_column(Numeric(10, 2))
    country_of_origin: Mapped[str] = mapped_column(String(100), default="")
    # Russian title for OZON (filled by a human — never auto-translated).
    name_ru: Mapped[str] = mapped_column(String(500), default="")
    # Feature bullets (Amazon bullet_point1-5), stored as a JSON array.
    bullets_json: Mapped[str] = mapped_column(Text, default="[]")
    # Lazada compulsory text blocks.
    highlights: Mapped[str] = mapped_column(Text, default="")
    box_contents: Mapped[str] = mapped_column(Text, default="")

    # The chosen supplier (the purchase side) — filled once the best
    # candidate is picked.
    supplier_platform: Mapped[str] = mapped_column(String(50), default="")
    supplier_url: Mapped[str] = mapped_column(String(1000), default="")
    supplier_price: Mapped[float | None] = mapped_column(Numeric(14, 2))
    supplier_currency: Mapped[str] = mapped_column(String(3), default="USD")

    # Actual purchase cost price — what we really pay for the item. This is
    # NOT the supplier's listed price: it is the negotiated / landed cost
    # (may include freight) and is what margins are computed against.
    cost_price: Mapped[float | None] = mapped_column(Numeric(14, 2))
    cost_currency: Mapped[str] = mapped_column(String(3), default="USD")

    status: Mapped[SourcingStatus] = mapped_column(
        Enum(SourcingStatus), default=SourcingStatus.PENDING, nullable=False
    )
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    candidates: Mapped[list["SupplierCandidate"]] = relationship(
        back_populates="item", cascade="all, delete-orphan"
    )

    @property
    def images(self) -> list:
        """Product image URLs as a list (empty list if none stored)."""
        try:
            parsed = json.loads(self.image_urls or "[]")
            return parsed if isinstance(parsed, list) else []
        except (ValueError, TypeError):
            return []

    @images.setter
    def images(self, value: list) -> None:
        self.image_urls = json.dumps([str(v) for v in value if v])

    @property
    def bullets(self) -> list:
        """Amazon feature bullets as a list (up to 5)."""
        try:
            parsed = json.loads(self.bullets_json or "[]")
            return parsed if isinstance(parsed, list) else []
        except (ValueError, TypeError):
            return []

    @bullets.setter
    def bullets(self, value: list) -> None:
        self.bullets_json = json.dumps([str(v) for v in value if v][:5])

    @property
    def best_candidate(self) -> "SupplierCandidate | None":
        for cand in self.candidates:
            if cand.is_best:
                return cand
        return None

    @property
    def margin(self) -> dict | None:
        """Gross margin of the sales-side price over the purchase cost.

        Returns {"amount", "pct"} only when the source price and the cost
        price are both filled and in the same currency; otherwise None.
        Never mixes currencies.
        """
        if self.source_price is None or self.cost_price is None:
            return None
        if (self.source_currency or "") != (self.cost_currency or ""):
            return None
        amount = float(self.source_price) - float(self.cost_price)
        pct = (amount / float(self.source_price) * 100) if float(self.source_price) else None
        return {"amount": amount, "pct": pct}


class SupplierCandidate(Base):
    __tablename__ = "supplier_candidates"

    id: Mapped[int] = mapped_column(primary_key=True)
    sourcing_item_id: Mapped[int] = mapped_column(
        ForeignKey("sourcing_items.id"), nullable=False
    )
    platform: Mapped[str] = mapped_column(String(50), nullable=False)
    url: Mapped[str] = mapped_column(String(1000), nullable=False)
    price: Mapped[float | None] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    note: Mapped[str] = mapped_column(String(500), default="")
    is_best: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    item: Mapped[SourcingItem] = relationship(back_populates="candidates")
