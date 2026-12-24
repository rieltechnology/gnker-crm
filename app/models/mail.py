"""Mail models — connected accounts and synced messages.

Sync workers (phase 3) fill these tables from Gmail / IMAP. Credentials
(OAuth tokens, IMAP/SMTP passwords) are stored encrypted in
`credentials_encrypted` — see app/services/crypto.py. The encryption key
lives in environment variables, never in the repository.
"""

import enum
from datetime import datetime

from sqlalchemy import (
    Index,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    Integer,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MailProvider(str, enum.Enum):
    GMAIL = "gmail"
    IMAP_SMTP = "imap_smtp"


class MailAccount(Base):
    __tablename__ = "mail_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    # Display name for the account, e.g. "Sales".
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    provider: Mapped[MailProvider] = mapped_column(
        Enum(MailProvider), nullable=False
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    can_send: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    # Fernet-encrypted JSON with the account's secrets: Gmail OAuth tokens
    # ({access_token, refresh_token, expires_at}) or IMAP/SMTP settings
    # ({imap_host, imap_port, imap_ssl, smtp_host, smtp_port, smtp_ssl,
    # password}). Empty until the account is connected.
    credentials_encrypted: Mapped[str] = mapped_column(Text, default="")
    # Gmail historyId for incremental sync (empty = full list on next run).
    gmail_history_id: Mapped[str] = mapped_column(String(255), default="")
    # Per-folder IMAP state as JSON: {folder: {uidvalidity, last_uid}}.
    sync_state: Mapped[str] = mapped_column(Text, default="{}")
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_sync_error: Mapped[str] = mapped_column(Text, default="")


class MessageDirection(str, enum.Enum):
    INCOMING = "incoming"
    OUTGOING = "outgoing"


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("account_id", "provider_id", name="uq_message_account_provider"),
        # Inbox/folder listings and unread badges filter by account,
        # folder, and deletion flag; threads group by thread_id.
        Index("ix_messages_account_folder", "account_id", "folder", "is_deleted"),
        Index("ix_messages_thread", "thread_id"),
        Index("ix_messages_received", "received_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("mail_accounts.id"), nullable=False
    )
    # Provider-side id (Gmail message id / IMAP UID scoped by folder is
    # NOT enough — the unique key is (account, provider_id); IMAP ids are
    # stored as "<folder>:<uid>").
    provider_id: Mapped[str | None] = mapped_column(String(255))
    direction: Mapped[MessageDirection] = mapped_column(
        Enum(MessageDirection), nullable=False
    )
    subject: Mapped[str] = mapped_column(String(500), default="")
    sender: Mapped[str] = mapped_column(String(255), default="")
    recipients: Mapped[str] = mapped_column(String(1000), default="")
    cc: Mapped[str] = mapped_column(String(1000), default="")
    body_text: Mapped[str] = mapped_column(Text, default="")
    body_html: Mapped[str] = mapped_column(Text, default="")
    # Mail folder as synced from the provider, e.g. INBOX, Sent, Trash.
    folder: Mapped[str] = mapped_column(String(50), default="INBOX")
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    thread_id: Mapped[str] = mapped_column(String(255), default="")
    # Raw RFC 5322 headers used for threading.
    message_id_header: Mapped[str] = mapped_column(String(255), default="")
    in_reply_to: Mapped[str] = mapped_column(String(255), default="")
    references_header: Mapped[str] = mapped_column(Text, default="")
    # Attachments as JSON: [{filename, size, content_type}].
    attachments_json: Mapped[str] = mapped_column(Text, default="[]")
    # Best-guess link to the CRM's own records (matched at sync time by
    # email address / domain; empty when nothing matches).
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    received_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Snooze （稍后处理） for this message; future = greyed in the list.
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime)
    # Cached Chinese translation of subject/body (workbench 翻译
    # button); empty until first translated. See
    # app/services/mail_translate.py.
    translated_subject: Mapped[str] = mapped_column(Text, default="")
    translated_body: Mapped[str] = mapped_column(Text, default="")
    translated_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Detected source language code (e.g. "de") for the inbox
    # language label; "" = not detected yet. Cached so list renders
    # never recompute. See app/services/language.py.
    detected_language: Mapped[str] = mapped_column(
        String(20), default=""
    )
    # Open tracking for outgoing mail (app/services/mail_tracking.py).
    # Empty token = not tracked. Opens may be client prefetch (Apple
    # MPP / Gmail proxy), not the person reading. IP stored hashed.
    tracking_token: Mapped[str] = mapped_column(
        String(64), default="", index=True
    )
    open_count: Mapped[int] = mapped_column(default=0)
    first_opened_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_opened_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_open_ua: Mapped[str] = mapped_column(String(255), default="")
    last_open_ip_hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
