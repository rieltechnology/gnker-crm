"""WhatsApp template broadcasts (batch 2) with cost guardrails.

Revision ID: b7c9d2e4f601
Revises: a1c4e7f9b203
Create Date: 2026-12-22

whatsapp_broadcasts + whatsapp_broadcast_recipients. Statuses are
plain varchar (never Postgres enums — Alembic does not create enum
types for new columns and SQLite tests would not catch it). Money
columns are Float USD estimates from the Meta rate card.
"""

revision = "b7c9d2e4f601"
down_revision = "a1c4e7f9b203"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.create_table(
        "whatsapp_broadcasts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("whatsapp_accounts.id"),
            nullable=False,
        ),
        sa.Column("template_name", sa.String(255), nullable=False),
        sa.Column("template_language", sa.String(20), server_default="en_US"),
        sa.Column("template_category", sa.String(30), server_default=""),
        sa.Column("variables_json", sa.Text(), server_default="[]"),
        sa.Column(
            "status", sa.String(30), nullable=False, server_default="draft"
        ),
        sa.Column("blocked_reason", sa.Text(), server_default=""),
        sa.Column("recipient_count", sa.Integer(), server_default="0"),
        sa.Column("estimated_cost_usd", sa.Float(), server_default="0"),
        sa.Column(
            "created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "whatsapp_broadcast_recipients",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "broadcast_id",
            sa.Integer(),
            sa.ForeignKey("whatsapp_broadcasts.id"),
            nullable=False,
        ),
        sa.Column("wa_id", sa.String(30), nullable=False),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("companies.id"),
            nullable=True,
        ),
        sa.Column(
            "person_id", sa.Integer(), sa.ForeignKey("people.id"), nullable=True
        ),
        sa.Column("country_code", sa.String(10), server_default=""),
        sa.Column("market_label", sa.String(50), server_default=""),
        sa.Column("unit_price_usd", sa.Float(), server_default="0"),
        sa.Column(
            "status", sa.String(30), nullable=False, server_default="pending"
        ),
        sa.Column("wa_message_id", sa.String(255), server_default=""),
        sa.Column("error", sa.Text(), server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_whatsapp_broadcast_recipients_broadcast",
        "whatsapp_broadcast_recipients",
        ["broadcast_id"],
    )
    op.create_index(
        "ix_whatsapp_broadcast_recipients_wa_message",
        "whatsapp_broadcast_recipients",
        ["wa_message_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_whatsapp_broadcast_recipients_wa_message",
        table_name="whatsapp_broadcast_recipients",
    )
    op.drop_index(
        "ix_whatsapp_broadcast_recipients_broadcast",
        table_name="whatsapp_broadcast_recipients",
    )
    op.drop_table("whatsapp_broadcast_recipients")
    op.drop_table("whatsapp_broadcasts")
