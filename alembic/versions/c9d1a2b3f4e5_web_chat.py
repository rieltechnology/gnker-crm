"""Website live-chat tables (self-built chat replacing tawk.to).

Revision ID: c9d1a2b3f4e5
Revises: b8e4f2a6c913
Create Date: 2026-12-18

Two new tables: web_chat_conversations + web_chat_messages.
status/sender are plain varchar columns, no Postgres enum types
(the linksite incident: Alembic does not create enum types for
op.add_column, and SQLite tests never catch it).
"""

revision = "c9d1a2b3f4e5"
down_revision = "b2c3d4e5f6a7"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.create_table(
        "web_chat_conversations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("visitor_token", sa.String(80), nullable=False),
        sa.Column(
            "source_page", sa.String(500), nullable=False, server_default=""
        ),
        sa.Column(
            "language", sa.String(20), nullable=False, server_default=""
        ),
        sa.Column(
            "status", sa.String(20), nullable=False, server_default="open"
        ),
        sa.Column(
            "needs_human",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "visitor_email",
            sa.String(255),
            nullable=False,
            server_default="",
        ),
        sa.Column(
            "ip_hash", sa.String(64), nullable=False, server_default=""
        ),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("last_message_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_web_chat_conv_token",
        "web_chat_conversations",
        ["visitor_token"],
        unique=True,
    )
    op.create_index(
        "ix_web_chat_conv_status_last",
        "web_chat_conversations",
        ["status", "last_message_at"],
    )
    op.create_table(
        "web_chat_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.Integer(),
            sa.ForeignKey("web_chat_conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sender", sa.String(20), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "is_read",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_web_chat_msg_conv_id",
        "web_chat_messages",
        ["conversation_id", "id"],
    )
    op.create_index(
        "ix_web_chat_msg_unread",
        "web_chat_messages",
        ["sender", "is_read"],
    )


def downgrade() -> None:
    op.drop_index("ix_web_chat_msg_unread", table_name="web_chat_messages")
    op.drop_index("ix_web_chat_msg_conv_id", table_name="web_chat_messages")
    op.drop_table("web_chat_messages")
    op.drop_index(
        "ix_web_chat_conv_status_last", table_name="web_chat_conversations"
    )
    op.drop_index("ix_web_chat_conv_token", table_name="web_chat_conversations")
    op.drop_table("web_chat_conversations")
