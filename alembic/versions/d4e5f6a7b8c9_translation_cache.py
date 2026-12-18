"""Translation cache columns: mail + website chat.

Revision ID: d4e5f6a7b8c9
Revises: c9d1a2b3f4e5
Create Date: 2026-12-18

Incoming mail translates to Chinese in the workbench and website
chat messages translate both ways; translations are cached on the
message rows so re-opening never calls the AI twice. Also caches
the detected mail language for the inbox language label. Plain
Text/DateTime/String columns only — no Postgres enum types (the
linksite incident).
"""

revision = "d4e5f6a7b8c9"
down_revision = "c9d1a2b3f4e5"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column(
            "translated_subject",
            sa.Text(),
            nullable=False,
            server_default="",
        ),
    )
    op.add_column(
        "messages",
        sa.Column(
            "translated_body",
            sa.Text(),
            nullable=False,
            server_default="",
        ),
    )
    op.add_column(
        "messages",
        sa.Column("translated_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "messages",
        sa.Column(
            "detected_language",
            sa.String(20),
            nullable=False,
            server_default="",
        ),
    )
    # Website chat: Chinese translation of visitor/AI messages for
    # the inbox, plus the agent's Chinese original when a reply was
    # auto-translated into the visitor's language before sending.
    op.add_column(
        "web_chat_messages",
        sa.Column(
            "body_zh", sa.Text(), nullable=False, server_default=""
        ),
    )
    op.add_column(
        "web_chat_messages",
        sa.Column(
            "original_body",
            sa.Text(),
            nullable=False,
            server_default="",
        ),
    )
    op.add_column(
        "web_chat_messages",
        sa.Column("translated_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("web_chat_messages", "translated_at")
    op.drop_column("web_chat_messages", "original_body")
    op.drop_column("web_chat_messages", "body_zh")
    op.drop_column("messages", "detected_language")
    op.drop_column("messages", "translated_at")
    op.drop_column("messages", "translated_body")
    op.drop_column("messages", "translated_subject")
