"""Phase 4 models — platform export, pricing fee rates, API tokens.

- ApiToken: per-user tokens for the collector browser extension. Only a
  SHA-256 hash is stored; the raw token is shown once at creation.
- FeeRate: editable per-platform commission / transaction / fulfillment
  fee data, seeded from app/data/fee_rates_seed.json (2026 public rates,
  with version + effective date + source). Platforms change rates often,
  so this is data, not code.
- SourcingPlatformPrice: one row per (sourcing item, target platform) —
  the editable per-platform selling price the export uses.
- ExportLog: one row per exported item (source platform -> target
  platform, SKU, time) so the same-platform ban is auditable.
"""

import hashlib
import json
import secrets
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# Platforms the CRM can generate upload files for. The iron rule: an item
# collected from one of these platforms may never be exported back to the
# same platform.
TARGET_PLATFORMS = [
    "Walmart", "Amazon", "Lazada", "OZON",
    "Etsy", "MercadoLibre", "Coupang", "Fruugo", "Allegro", "eMAG",
]

# Default selling currency per target platform (editable per price row).
PLATFORM_CURRENCIES = {
    "Walmart": "USD",
    "Amazon": "USD",
    "Lazada": "USD",
    "OZON": "RUB",
    "Etsy": "USD",
    "MercadoLibre": "MXN",
    "Coupang": "KRW",
    "Fruugo": "EUR",
    "Allegro": "PLN",
    "eMAG": "RON",
}

# Fulfillment modes offered per platform in the pricing calculator.
FULFILLMENT_MODES = {
    "Walmart": ["WFS", "自发"],
    "Amazon": ["FBA", "FBM"],
    "Lazada": ["Lazada 物流"],
    "OZON": ["FBO", "FBS", "realFBS"],
    "Etsy": ["自发"],
    "MercadoLibre": ["自发"],
    "Coupang": ["自发"],
    "Fruugo": ["自发"],
    "Allegro": ["自发"],
    "eMAG": ["自发"],
}


def allowed_targets(source_platform: str) -> list:
    """Target platforms for an item collected from `source_platform`.

    The source platform itself is always excluded — that is the iron rule.
    Items from platforms we do not export to (eBay, Shopee, …) may go to
    any of the ten.
    """
    return [p for p in TARGET_PLATFORMS if p != (source_platform or "").strip()]


class ApiToken(Base):
    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # SHA-256 of the raw token. The raw value is never stored.
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # First 8 chars of the raw token, shown in the UI so a token can be
    # recognised without ever revealing it.
    prefix: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    user: Mapped["User"] = relationship("User")  # noqa: F821


def generate_api_token() -> tuple[str, str]:
    """Return (raw_token, sha256_hex). The raw token is shown once."""
    raw = "gnker_" + secrets.token_urlsafe(32)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return raw, digest


class FeeRate(Base):
    __tablename__ = "fee_rates"

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(50), nullable=False)
    # Product category this row applies to ("" = platform default row).
    category: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # Fulfillment mode this row applies to ("" = any / commission row).
    fulfillment_mode: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    # Commission as a percent of the selling price. Null means "the public
    # rate is a range / category-specific and no point value is known" —
    # the calculator then uses 0% and warns instead of inventing a number.
    commission_pct: Mapped[float | None] = mapped_column(Numeric(6, 3))
    commission_min: Mapped[float | None] = mapped_column(Numeric(14, 2))
    # Extra transaction / acquiring fee as a percent of the selling price.
    transaction_fee_pct: Mapped[float | None] = mapped_column(Numeric(6, 3))
    # Flat fee per order, in `currency`.
    fixed_fee: Mapped[float | None] = mapped_column(Numeric(14, 2))
    # Flat fulfillment fee per item, in `currency` (estimate; see notes).
    fulfillment_fee: Mapped[float | None] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="USD")
    # Price-band commission tiers, JSON list of {"max": number|null,
    # "pct": number|null} in ascending order. A null pct means the band's
    # rate is category-specific and unknown (warn, use 0%).
    tiers_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    version: Mapped[str] = mapped_column(String(50), nullable=False, default="2026-11-28")
    effective_date: Mapped[date | None] = mapped_column(Date)
    source: Mapped[str] = mapped_column(Text, nullable=False, default="")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    @property
    def tiers(self) -> list:
        try:
            parsed = json.loads(self.tiers_json or "[]")
            return parsed if isinstance(parsed, list) else []
        except (ValueError, TypeError):
            return []


class SourcingPlatformPrice(Base):
    __tablename__ = "sourcing_platform_prices"
    __table_args__ = (
        UniqueConstraint("sourcing_item_id", "platform", name="uq_item_platform_price"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    sourcing_item_id: Mapped[int] = mapped_column(
        ForeignKey("sourcing_items.id"), nullable=False
    )
    platform: Mapped[str] = mapped_column(String(50), nullable=False)
    # Selling price on this platform, in `currency`. This is the price the
    # export file uses; it starts as the calculator's suggestion and the
    # user may override it.
    price: Mapped[float | None] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="USD")
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Shipping estimate the user enters (OZON/Lazada freight is not a fixed
    # rate — it is always a user estimate, never a made-up constant).
    shipping_estimate: Mapped[float | None] = mapped_column(Numeric(14, 2))
    fulfillment_mode: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    target_margin_pct: Mapped[float | None] = mapped_column(Numeric(6, 2))
    # Manual FX rate: cost currency -> this platform's currency.
    fx_rate: Mapped[float | None] = mapped_column(Numeric(14, 6))
    # Pre-discount / list price (OZON old_price). Empty when unused.
    old_price: Mapped[float | None] = mapped_column(Numeric(14, 2))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    item: Mapped["SourcingItem"] = relationship("SourcingItem")  # noqa: F821


class ExportLog(Base):
    __tablename__ = "export_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    sourcing_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("sourcing_items.id")
    )
    sku: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    source_platform: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    target_platform: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    file_format: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
