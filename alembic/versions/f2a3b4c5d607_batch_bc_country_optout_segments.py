"""Batch B/C: web-chat source country, opt-out flags, AI draft
decision log, saved segments.

Plain varchar/bool/int columns only — no Postgres enums.
"""

import sqlalchemy as sa
from alembic import op

revision = "f2a3b4c5d607"
down_revision = "e1f2a3b4c605"
branch_labels = None
depends_on = None

_OPT_OUT_COLS = (
    ("whatsapp_opt_out", sa.Boolean()),
    ("messenger_opt_out", sa.Boolean()),
    ("email_opt_out", sa.Boolean()),
    ("opt_out_at", sa.DateTime()),
    ("opt_out_source", sa.String(50)),
)


def upgrade() -> None:
    op.add_column(
        "web_chat_conversations",
        sa.Column("visitor_country_code", sa.String(2), server_default=""),
    )
    op.add_column(
        "web_chat_conversations",
        sa.Column("visitor_country", sa.String(100), server_default=""),
    )
    for table in ("people", "companies"):
        for name, type_ in _OPT_OUT_COLS:
            default = sa.false() if isinstance(type_, sa.Boolean) else (
                "" if isinstance(type_, sa.String) else None
            )
            op.add_column(
                table, sa.Column(name, type_, server_default=default)
            )
    op.add_column(
        "whatsapp_conversations",
        sa.Column("opt_out", sa.Boolean(), server_default=sa.false()),
    )
    op.add_column(
        "messenger_conversations",
        sa.Column("opt_out", sa.Boolean(), server_default=sa.false()),
    )
    op.create_table(
        "ai_draft_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("sites.id"),
                  server_default="1", index=True),
        sa.Column("channel", sa.String(20), server_default=""),
        sa.Column("conversation_ref", sa.String(120), server_default=""),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("blocked_reasons", sa.Text(), server_default="[]"),
        sa.Column("blocked", sa.Boolean(), server_default=sa.false()),
        sa.Column("sources_json", sa.Text(), server_default="[]"),
        sa.Column("similarity", sa.Float(), server_default="0"),
        sa.Column("draft_text", sa.Text(), server_default=""),
        sa.Column("outcome", sa.String(20), server_default="pending",
                  nullable=False),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("decided_at", sa.DateTime()),
    )
    op.create_index(
        "ix_ai_draft_logs_channel_created", "ai_draft_logs",
        ["channel", "created_at"],
    )
    op.create_table(
        "segments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("sites.id"),
                  server_default="1", index=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("filters_json", sa.Text(), server_default="{}"),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("created_at", sa.DateTime()),
    )


def downgrade() -> None:
    op.drop_table("segments")
    op.drop_index("ix_ai_draft_logs_channel_created", table_name="ai_draft_logs")
    op.drop_table("ai_draft_logs")
    op.drop_column("messenger_conversations", "opt_out")
    op.drop_column("whatsapp_conversations", "opt_out")
    for table in ("companies", "people"):
        for name, _type in reversed(_OPT_OUT_COLS):
            op.drop_column(table, name)
    op.drop_column("web_chat_conversations", "visitor_country")
    op.drop_column("web_chat_conversations", "visitor_country_code")
