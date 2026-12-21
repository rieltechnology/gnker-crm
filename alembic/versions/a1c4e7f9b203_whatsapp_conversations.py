"""WhatsApp conversation management layer (batch 1).

Revision ID: a1c4e7f9b203
Revises: e1f2a3b4c5d6
Create Date: 2026-12-21

One row per (account, customer wa_id): assignment, status
(pending/following/done as plain varchar — no Postgres enum type,
per the linksite incident), internal note, last inbound/outbound
timestamps. Existing messages are backfilled into conversation
rows (status pending, last_* from message direction maxima).
"""

revision = "a1c4e7f9b203"
down_revision = "e1f2a3b4c5d6"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op

BACKFILL_SQL = """
INSERT INTO whatsapp_conversations (
    account_id, wa_id, assigned_user_id, status, internal_note,
    last_inbound_at, last_outbound_at, created_at, updated_at
)
SELECT
    account_id,
    wa_id,
    NULL,
    'pending',
    '',
    MAX(CASE WHEN CAST(direction AS VARCHAR) IN ('INCOMING', 'incoming')
             THEN COALESCE(received_at, created_at) END),
    MAX(CASE WHEN CAST(direction AS VARCHAR) IN ('OUTGOING', 'outgoing')
             THEN COALESCE(received_at, created_at) END),
    MIN(created_at),
    MAX(created_at)
FROM whatsapp_messages
GROUP BY account_id, wa_id
"""


def upgrade() -> None:
    op.create_table(
        "whatsapp_conversations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("whatsapp_accounts.id"),
            nullable=False,
        ),
        sa.Column("wa_id", sa.String(30), nullable=False),
        sa.Column(
            "assigned_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=True,
        ),
        sa.Column(
            "status",
            sa.String(30),
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "internal_note",
            sa.Text(),
            nullable=False,
            server_default="",
        ),
        sa.Column("last_inbound_at", sa.DateTime(), nullable=True),
        sa.Column("last_outbound_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "account_id", "wa_id", name="uq_whatsapp_conversation_account_wa"
        ),
    )
    # Backfill from messages. No bound parameters, so the Postgres
    # ambiguous-parameter pitfall does not apply. direction is a
    # Postgres enum storing member NAMES (INCOMING/OUTGOING) while
    # SQLite stores values (incoming/outgoing) — CAST + both spellings
    # covers both (caught on prod deploy 2026-12-21).
    op.execute(BACKFILL_SQL)


def downgrade() -> None:
    op.drop_table("whatsapp_conversations")
