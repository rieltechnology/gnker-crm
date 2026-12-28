"""WhatsApp QR channel (unofficial Baileys protocol) models.

COMPLETELY SEPARATE from the official Cloud API tables
(`whatsapp_accounts` / `whatsapp_conversations` /
`whatsapp_messages`): the QR channel is a throwaway-number trial
over an unofficial protocol, so its conversations and messages
live in their own tables and never mix with official customer
conversations, broadcast quotas or automation.

All status / direction columns are plain varchar — never Postgres
enums (same rule as Messenger/WhatsApp; Alembic does not create
enum types for new columns).
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

# Message direction (plain varchar).
DIRECTION_INCOMING = "incoming"
DIRECTION_OUTGOING = "outgoing"

# Message status (plain varchar): received (incoming);
# sent / failed (outgoing).
STATUS_RECEIVED = "received"
STATUS_SENT = "sent"
STATUS_FAILED = "failed"


class WhatsappQrConversation(Base):
    """One row per peer phone on the QR (small-number) channel."""

    __tablename__ = "whatsapp_qr_conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    # Peer number, bare digits with country code (e.g. 85291234567).
    peer_phone: Mapped[str] = mapped_column(
        String(30), nullable=False, unique=True
    )
    peer_name: Mapped[str] = mapped_column(String(255), default="")
    unread: Mapped[int] = mapped_column(Integer, default=0)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )


class WhatsappQrMessage(Base):
    __tablename__ = "whatsapp_qr_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("whatsapp_qr_conversations.id"), nullable=False, index=True
    )
    # incoming / outgoing (plain varchar, see constants above).
    direction: Mapped[str] = mapped_column(String(20), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, default="")
    # Baileys message id; unique dedup key for gateway redelivery
    # and for the fromMe echo of our own sends. NULL when the
    # gateway returned no id.
    provider_id: Mapped[str | None] = mapped_column(
        String(255), unique=True
    )
    # received / sent / failed (plain varchar).
    status: Mapped[str] = mapped_column(String(30), default=STATUS_RECEIVED)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, index=True
    )
