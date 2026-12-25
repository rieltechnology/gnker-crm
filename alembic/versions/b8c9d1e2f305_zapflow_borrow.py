"""Zapflow borrow: UTM attribution + WhatsApp AI human-pause.

Plain varchar columns only (no Postgres enums — Alembic does not
create enum types for add_column, SQLite tests would not catch it).
"""

import sqlalchemy as sa
from alembic import op

revision = "b8c9d1e2f305"
down_revision = "a7b8c9d1e204"
branch_labels = None
depends_on = None

_UTM = ("utm_source", "utm_medium", "utm_campaign")


def upgrade() -> None:
    for table in ("people", "whatsapp_conversations", "web_chat_conversations"):
        for column in _UTM:
            op.add_column(
                table,
                sa.Column(
                    column, sa.String(length=120),
                    nullable=False, server_default="",
                ),
            )
    op.add_column(
        "whatsapp_conversations",
        sa.Column("ai_paused_until", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("whatsapp_conversations", "ai_paused_until")
    for table in ("people", "whatsapp_conversations", "web_chat_conversations"):
        for column in _UTM:
            op.drop_column(table, column)
