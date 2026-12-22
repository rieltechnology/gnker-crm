"""Product assets — datasheets, certificates and supporting files.

One row per uploaded file version. The current version of a datasheet
or of a given certificate type is flagged ``is_current``; superseded
versions stay in the table (and on disk) so their history remains
downloadable. Files live under ``UPLOADS_DIR/product-assets/`` and are
only served through the authenticated download route — unlike the
document library's hosted links, certificates are never public.
"""

import enum
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class ProductAssetType(str, enum.Enum):
    DATASHEET = "datasheet"
    CERTIFICATE = "certificate"
    OTHER = "other"


class CertificateType(str, enum.Enum):
    ISO = "ISO"
    CE = "CE"
    FCC = "FCC"
    ROHS = "RoHS"
    UN38_3 = "UN38.3"
    OTHER = "other"


# Certificate types the completeness view tracks for every product.
TRACKED_CERT_TYPES = (
    CertificateType.ISO,
    CertificateType.CE,
    CertificateType.FCC,
    CertificateType.ROHS,
    CertificateType.UN38_3,
)

ASSET_TYPE_LABELS = {
    ProductAssetType.DATASHEET: "Datasheet",
    ProductAssetType.CERTIFICATE: "证书",
    ProductAssetType.OTHER: "其他资料",
}

CERT_TYPE_LABELS = {
    CertificateType.ISO: "ISO",
    CertificateType.CE: "CE",
    CertificateType.FCC: "FCC",
    CertificateType.ROHS: "RoHS",
    CertificateType.UN38_3: "UN38.3",
    CertificateType.OTHER: "其他证书",
}


class ProductAsset(Base):
    __tablename__ = "product_assets"
    __table_args__ = (
        Index(
            "ix_product_assets_product_type_current",
            "product_id",
            "asset_type",
            "is_current",
        ),
        Index("ix_product_assets_expiry_date", "expiry_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    asset_type: Mapped[ProductAssetType] = mapped_column(
        Enum(ProductAssetType), nullable=False
    )
    # Only for asset_type=certificate; NULL otherwise.
    cert_type: Mapped[CertificateType | None] = mapped_column(
        Enum(CertificateType), nullable=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    # Relative storage path under the uploads directory.
    stored_path: Mapped[str] = mapped_column(String(500), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    mime: Mapped[str] = mapped_column(
        String(255), default="application/octet-stream", nullable=False
    )
    version: Mapped[str] = mapped_column(String(100), default="")
    issued_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_current: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    # The previous current version this upload replaced, if any.
    supersedes_id: Mapped[int | None] = mapped_column(
        ForeignKey("product_assets.id"), nullable=True
    )
    notes: Mapped[str] = mapped_column(Text, default="")
    # WordPress media-library binding (Phase 2 sync). Set once this
    # exact version has been uploaded; re-syncs reuse it instead of
    # duplicating media. A new version is a new row, so it uploads
    # fresh media.
    wp_media_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    wp_media_url: Mapped[str] = mapped_column(String(1000), default="")
    wp_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    uploaded_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    product: Mapped["Product"] = relationship(back_populates="assets")
    supersedes: Mapped["ProductAsset | None"] = relationship(
        "ProductAsset", remote_side="ProductAsset.id"
    )
    uploader: Mapped["User | None"] = relationship("User")

    @property
    def type_label(self) -> str:
        if self.asset_type == ProductAssetType.CERTIFICATE and self.cert_type:
            return CERT_TYPE_LABELS.get(self.cert_type, self.cert_type.value)
        return ASSET_TYPE_LABELS.get(self.asset_type, self.asset_type.value)

    def expiry_status(self, today: date | None = None) -> str:
        """expired / expiring (within 90 days) / valid / no_expiry."""
        if self.expiry_date is None:
            return "no_expiry"
        today = today or date.today()
        if self.expiry_date < today:
            return "expired"
        if (self.expiry_date - today).days <= 90:
            return "expiring"
        return "valid"

    def days_to_expiry(self, today: date | None = None) -> int | None:
        if self.expiry_date is None:
            return None
        return (self.expiry_date - (today or date.today())).days
