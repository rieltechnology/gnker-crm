"""Web-chat console: management status, assignee, identity link,
lead grading, offline-email counters on web_chat_conversations.

Plain varchar/bool/int columns only (no Postgres enums). Backfill:
closed -> done, needs_human -> pending, otherwise following.
"""

import sqlalchemy as sa
from alembic import op

revision = "b4c9d1e2f807"
down_revision = "f3b8c1d2e905"
branch_labels = None
depends_on = None

COLUMNS = [
    ("mgmt_status", sa.String(20), "pending"),
    ("assigned_user_id", sa.Integer(), None),
    ("internal_note", sa.Text(), ""),
    ("person_id", sa.Integer(), None),
    ("company_id", sa.Integer(), None),
    ("high_intent", sa.Boolean(), False),
    ("email_opt_out", sa.Boolean(), False),
    ("offline_emails_today", sa.Integer(), 0),
    ("offline_email_date", sa.String(10), ""),
    ("last_visitor_at", sa.DateTime(), None),
    ("summary_sent_at", sa.DateTime(), None),
]


def upgrade() -> None:
    for name, type_, default in COLUMNS:
        kwargs = {}
        if default is not None:
            kwargs["server_default"] = (
                sa.text("false") if default is False else str(default)
            )
            kwargs["nullable"] = False
        op.add_column(
            "web_chat_conversations", sa.Column(name, type_, **kwargs)
        )
    op.execute(
        "UPDATE web_chat_conversations SET mgmt_status = CASE "
        "WHEN status = 'closed' THEN 'done' "
        "WHEN needs_human THEN 'pending' ELSE 'following' END"
    )
    op.execute(
        "UPDATE web_chat_conversations SET last_visitor_at = "
        "(SELECT MAX(created_at) FROM web_chat_messages "
        "WHERE web_chat_messages.conversation_id = "
        "web_chat_conversations.id AND sender = 'visitor')"
    )


def downgrade() -> None:
    for name, _type, _default in reversed(COLUMNS):
        op.drop_column("web_chat_conversations", name)
