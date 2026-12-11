"""WordPress sync operation log (Product Assets Phase 2).

One row per publish attempt (including retries, which create a new
row). ``action``/``status`` are plain strings, not Postgres enums, so
adding a future action never needs an enum-type migration.
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# action values
ACTION_PUBLISH = "publish"
ACTION_TEST_CONNECTION = "test_connection"

# status values
STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"


class WpSyncLog(Base):
    __tablename__ = "wp_sync_log"
    __table_args__ = (
        Index("ix_wp_sync_log_product_created", "product_id", "created_at"),
        Index("ix_wp_sync_log_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # Nullable + SET NULL so the audit trail survives a product delete;
    # a retry then reports the product is gone instead of crashing.
    product_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(
        String(50), default=ACTION_PUBLISH, nullable=False
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    # Human-readable summary (media ids, page id, warm result, or the
    # failure reason). Never contains credentials.
    detail: Mapped[str] = mapped_column(Text, default="")
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )

    product: Mapped["Product | None"] = relationship("Product")
    user: Mapped["User | None"] = relationship("User")

    @property
    def is_failed(self) -> bool:
        return self.status == STATUS_FAILED
