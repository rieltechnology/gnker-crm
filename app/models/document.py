"""Document model — a file in the central document library."""

import enum
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class DocumentCategory(str, enum.Enum):
    DOCUMENTS = "documents"  # general documents
    QUOTES = "quotes"        # quotation files
    PRODUCTS = "products"    # product images and datasheets


class DocumentFolder(Base):
    """A user-created folder organising library files.

    Folders are database rows only — never filesystem paths — so a
    folder name can be anything the user types (including Chinese)
    without any traversal risk. `parent_id` allows nesting; NULL
    means a top-level folder. Files with no folder live at the root
    ("未分类" in the UI).
    """

    __tablename__ = "document_folders"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("document_folders.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    parent: Mapped["DocumentFolder | None"] = relationship(
        "DocumentFolder", remote_side="DocumentFolder.id", back_populates="children"
    )
    children: Mapped[list["DocumentFolder"]] = relationship(
        "DocumentFolder", back_populates="parent"
    )
    documents: Mapped[list["Document"]] = relationship(
        "Document", back_populates="folder"
    )


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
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
    # User-created folder this file lives in; NULL = root (未分类）.
    folder_id: Mapped[int | None] = mapped_column(
        ForeignKey("document_folders.id"), nullable=True
    )
    folder: Mapped["DocumentFolder | None"] = relationship(
        "DocumentFolder", back_populates="documents"
    )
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
