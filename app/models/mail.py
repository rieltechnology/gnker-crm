"""Mail models — connected accounts and synced messages.

Sync workers (phase 3) fill these tables from Gmail / IMAP. No credentials
are stored here; account secrets live in environment variables or the
deployment secret store, never in the repository.
"""

import enum
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MailProvider(str, enum.Enum):
    GMAIL = "gmail"
    IMAP_SMTP = "imap_smtp"


class MailAccount(Base):
    __tablename__ = "mail_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Display name for the account, e.g. "Sales".
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    provider: Mapped[MailProvider] = mapped_column(
        Enum(MailProvider), nullable=False
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    can_send: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class MessageDirection(str, enum.Enum):
    INCOMING = "incoming"
    OUTGOING = "outgoing"


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("mail_accounts.id"), nullable=False
    )
    direction: Mapped[MessageDirection] = mapped_column(
        Enum(MessageDirection), nullable=False
    )
    subject: Mapped[str] = mapped_column(String(500), default="")
    sender: Mapped[str] = mapped_column(String(255), default="")
    recipients: Mapped[str] = mapped_column(String(1000), default="")
    body_text: Mapped[str] = mapped_column(Text, default="")
    # Mail folder as synced from the provider, e.g. INBOX, Sent, Drafts.
    folder: Mapped[str] = mapped_column(String(50), default="INBOX")
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    thread_id: Mapped[str] = mapped_column(String(255), default="")
    received_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
