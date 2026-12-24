"""Conversation snooze （稍后处理） on all four channels.

Adds nullable snoozed_until to whatsapp_conversations,
messenger_conversations, web_chat_conversations and messages
(mail). Attention grading itself is computed at render time
(app/services/attention.py) — no stored level column.
"""

import sqlalchemy as sa
from alembic import op

revision = "a7b8c9d1e204"
down_revision = "f6a7b8c9d103"
branch_labels = None
depends_on = None

TABLES = (
    "whatsapp_conversations",
    "messenger_conversations",
    "web_chat_conversations",
    "messages",
)


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("snoozed_until", sa.DateTime(), nullable=True))


def downgrade() -> None:
    for table in TABLES:
        op.drop_column(table, "snoozed_until")
