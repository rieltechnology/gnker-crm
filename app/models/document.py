"""Document model — a file in the central document library."""

import enum
from datetime import datetime

from sqlalchemy import DateTime, Enum, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class DocumentCategory(str, enum.Enum):
    DOCUMENTS = "documents"  # general documents
    QUOTES = "quotes"        # quotation files
    PRODUCTS = "products"    # product images and datasheets


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[DocumentCategory] = mapped_column(
        Enum(DocumentCategory), default=DocumentCategory.DOCUMENTS, nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    # Relative storage path under the uploads directory.
    path: Mapped[str] = mapped_column(String(500), nullable=False)
    note: Mapped[str] = mapped_column(String(500), default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    # Old crm-hooks library id (millisecond timestamp string) — kept
    # for the /mail/api/docs/file/<legacy_id> compat redirect and for
    # tracing a file back to the old index.json. Unique: one old id
    # maps to exactly one row (see scripts/migrate_docs_library.py).
    legacy_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True, unique=True
    )
    # SHA-256 of the stored file. Unique: the old library had one
    # byte-identical duplicate pair; dedup drops it at migration time
    # and the constraint stops a second copy from creeping back in.
    sha256: Mapped[str | None] = mapped_column(
        String(64), nullable=True, unique=True
    )
    # Image pixel size (webp dimensions from the file header). NULL for
    # non-image files; the list page shows it without reading the file.
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
