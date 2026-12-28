"""WhatsApp QR channel tables (unofficial Baileys gateway).

Separate from the official Cloud API tables on purpose: the QR
channel is a throwaway-number trial and must never mix with
official conversations. direction/status are plain varchar,
never Postgres enums.

Revision ID: e8a1b2c3d901
Revises: d0e2f3a4b507
"""

import sqlalchemy as sa
from alembic import op

revision = "e8a1b2c3d901"
down_revision = "d0e2f3a4b507"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "whatsapp_qr_conversations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("site_id", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("peer_phone", sa.String(length=30), nullable=False),
        sa.Column("peer_name", sa.String(length=255), server_default=""),
        sa.Column("unread", sa.Integer(), server_default="0"),
        sa.Column("last_message_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["site_id"], ["sites.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("peer_phone"),
    )
    op.create_index(
        "ix_whatsapp_qr_conversations_site_id",
        "whatsapp_qr_conversations",
        ["site_id"],
    )
    op.create_table(
        "whatsapp_qr_messages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("conversation_id", sa.Integer(), nullable=False),
        sa.Column("direction", sa.String(length=20), nullable=False),
        sa.Column("body_text", sa.Text(), server_default=""),
        sa.Column("provider_id", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=30), server_default="received"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["whatsapp_qr_conversations.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider_id"),
    )
    op.create_index(
        "ix_whatsapp_qr_messages_conversation_id",
        "whatsapp_qr_messages",
        ["conversation_id"],
    )
    op.create_index(
        "ix_whatsapp_qr_messages_created_at",
        "whatsapp_qr_messages",
        ["created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_whatsapp_qr_messages_created_at", table_name="whatsapp_qr_messages"
    )
    op.drop_index(
        "ix_whatsapp_qr_messages_conversation_id",
        table_name="whatsapp_qr_messages",
    )
    op.drop_table("whatsapp_qr_messages")
    op.drop_index(
        "ix_whatsapp_qr_conversations_site_id",
        table_name="whatsapp_qr_conversations",
    )
    op.drop_table("whatsapp_qr_conversations")
