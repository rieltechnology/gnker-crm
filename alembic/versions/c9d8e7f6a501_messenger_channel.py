"""Facebook Messenger channel tables.

Revision ID: c9d8e7f6a501
Revises: b7c9d2e4f601
Create Date: 2026-12-22

messenger_accounts / messenger_conversations / messenger_messages /
messenger_webhook_events. Statuses and direction are plain varchar
(never Postgres enums — Alembic does not create enum types for new
columns and SQLite tests would not catch it).
"""

revision = "c9d8e7f6a501"
down_revision = "b7c9d2e4f601"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.create_table(
        "messenger_accounts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("page_id", sa.String(100), nullable=False, unique=True),
        sa.Column("page_name", sa.String(255), server_default=""),
        sa.Column("credentials_encrypted", sa.Text(), server_default=""),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true()),
        sa.Column("last_sync_at", sa.DateTime(), nullable=True),
        sa.Column("last_sync_error", sa.Text(), server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "messenger_conversations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("messenger_accounts.id"),
            nullable=False,
        ),
        sa.Column("psid", sa.String(100), nullable=False),
        sa.Column("customer_name", sa.String(255), server_default=""),
        sa.Column(
            "status", sa.String(30), nullable=False, server_default="pending"
        ),
        sa.Column(
            "assigned_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=True,
        ),
        sa.Column("internal_note", sa.Text(), nullable=False, server_default=""),
        sa.Column("unread_count", sa.Integer(), server_default="0"),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("companies.id"),
            nullable=True,
        ),
        sa.Column(
            "person_id", sa.Integer(), sa.ForeignKey("people.id"), nullable=True
        ),
        sa.Column("last_inbound_at", sa.DateTime(), nullable=True),
        sa.Column("last_outbound_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "account_id", "psid", name="uq_messenger_conversation_account_psid"
        ),
    )
    op.create_table(
        "messenger_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("messenger_accounts.id"),
            nullable=False,
        ),
        sa.Column(
            "conversation_id",
            sa.Integer(),
            sa.ForeignKey("messenger_conversations.id"),
            nullable=True,
        ),
        sa.Column("mid", sa.String(255), nullable=True),
        sa.Column("direction", sa.String(20), nullable=False),
        sa.Column("psid", sa.String(100), nullable=False, server_default=""),
        sa.Column("body_text", sa.Text(), server_default=""),
        sa.Column("attachments_json", sa.Text(), server_default="[]"),
        sa.Column("is_echo", sa.Boolean(), server_default=sa.false()),
        sa.Column("status", sa.String(30), server_default="received"),
        sa.Column("status_error", sa.Text(), server_default=""),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("read_at", sa.DateTime(), nullable=True),
        sa.Column("is_read", sa.Boolean(), server_default=sa.false()),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "account_id", "mid", name="uq_messenger_message_account_mid"
        ),
    )
    op.create_table(
        "messenger_webhook_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("messenger_accounts.id"),
            nullable=True,
        ),
        sa.Column("event_type", sa.String(50), server_default="unknown"),
        sa.Column("mid", sa.String(255), server_default=""),
        sa.Column("payload_json", sa.Text(), server_default="{}"),
        sa.Column("processed", sa.Boolean(), server_default=sa.false()),
        sa.Column("error", sa.Text(), server_default=""),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("messenger_webhook_events")
    op.drop_table("messenger_messages")
    op.drop_table("messenger_conversations")
    op.drop_table("messenger_accounts")
