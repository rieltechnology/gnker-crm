"""Mail open-tracking columns on messages.

Revision ID: e1f2a3b4c5d6
Revises: d4e5f6a7b8c9
Create Date: 2026-12-19

Outgoing mail embeds a 1x1 pixel bound to tracking_token; pixel
loads bump open_count and the first/last timestamps. Opener IP is
stored only as a SHA-256 hash. Plain columns, no enum types.
"""

revision = "e1f2a3b4c5d6"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column(
            "tracking_token",
            sa.String(64),
            nullable=False,
            server_default="",
        ),
    )
    op.create_index(
        "ix_messages_tracking_token", "messages", ["tracking_token"]
    )
    op.add_column(
        "messages",
        sa.Column(
            "open_count", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "messages", sa.Column("first_opened_at", sa.DateTime(), nullable=True)
    )
    op.add_column(
        "messages", sa.Column("last_opened_at", sa.DateTime(), nullable=True)
    )
    op.add_column(
        "messages",
        sa.Column(
            "last_open_ua", sa.String(255), nullable=False, server_default=""
        ),
    )
    op.add_column(
        "messages",
        sa.Column(
            "last_open_ip_hash",
            sa.String(64),
            nullable=False,
            server_default="",
        ),
    )


def downgrade() -> None:
    op.drop_column("messages", "last_open_ip_hash")
    op.drop_column("messages", "last_open_ua")
    op.drop_column("messages", "last_opened_at")
    op.drop_column("messages", "first_opened_at")
    op.drop_column("messages", "open_count")
    op.drop_index("ix_messages_tracking_token", table_name="messages")
    op.drop_column("messages", "tracking_token")
