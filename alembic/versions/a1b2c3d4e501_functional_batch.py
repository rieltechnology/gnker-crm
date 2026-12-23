"""Functional commercial batch: notifications, saved views, reply
templates, undo, preferences, internal chat, soft-delete, pinned notes.

Revision ID: a1b2c3d4e501
Revises: f2a3b4c5d607
"""

import sqlalchemy as sa
from alembic import op

revision = "a1b2c3d4e501"
down_revision = "f2a3b4c5d607"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "notifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("sites.id"),
                  server_default="1", index=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), index=True),
        sa.Column("kind", sa.String(40), server_default=""),
        sa.Column("title", sa.String(255), server_default=""),
        sa.Column("body", sa.Text(), server_default=""),
        sa.Column("url", sa.String(500), server_default=""),
        sa.Column("dedupe_key", sa.String(255), server_default=""),
        sa.Column("is_read", sa.Boolean(), server_default=sa.false()),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("read_at", sa.DateTime()),
        sa.UniqueConstraint("user_id", "dedupe_key", name="uq_notification_dedupe"),
    )
    op.create_index("ix_notifications_user_read", "notifications",
                    ["user_id", "is_read"])
    op.create_table(
        "saved_views",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("sites.id"),
                  server_default="1", index=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), index=True),
        sa.Column("page", sa.String(40), server_default=""),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("query", sa.String(1000), server_default=""),
        sa.Column("is_shared", sa.Boolean(), server_default=sa.false()),
        sa.Column("created_at", sa.DateTime()),
    )
    op.create_index("ix_saved_views_user_page", "saved_views", ["user_id", "page"])
    op.create_table(
        "reply_templates",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("sites.id"),
                  server_default="1", index=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("category", sa.String(60), server_default=""),
        sa.Column("channel", sa.String(30), server_default="all"),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime()),
    )
    op.create_table(
        "undo_actions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("token", sa.String(64), unique=True, index=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), index=True),
        sa.Column("kind", sa.String(60), server_default=""),
        sa.Column("payload_json", sa.Text(), server_default="{}"),
        sa.Column("label", sa.String(255), server_default=""),
        sa.Column("expires_at", sa.DateTime()),
        sa.Column("used_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime()),
    )
    op.create_table(
        "user_preferences",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"),
                  unique=True, index=True),
        sa.Column("theme", sa.String(20), server_default="light"),
        sa.Column("columns_json", sa.Text(), server_default="{}"),
        sa.Column("onboarded", sa.Boolean(), server_default=sa.false()),
        sa.Column("updated_at", sa.DateTime()),
    )
    op.create_table(
        "internal_conversations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("sites.id"),
                  server_default="1", index=True),
        sa.Column("kind", sa.String(10), server_default="dm"),
        sa.Column("title", sa.String(255), server_default=""),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime()),
    )
    op.create_table(
        "internal_members",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("conversation_id", sa.Integer(),
                  sa.ForeignKey("internal_conversations.id"), index=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), index=True),
        sa.Column("last_read_message_id", sa.Integer(), server_default="0"),
        sa.Column("joined_at", sa.DateTime()),
        sa.UniqueConstraint("conversation_id", "user_id",
                            name="uq_internal_member"),
    )
    op.create_index("ix_internal_members_user", "internal_members", ["user_id"])
    op.create_table(
        "internal_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("conversation_id", sa.Integer(),
                  sa.ForeignKey("internal_conversations.id"), index=True),
        sa.Column("sender_id", sa.Integer(), sa.ForeignKey("users.id"), index=True),
        sa.Column("body", sa.Text(), server_default=""),
        sa.Column("reply_to_id", sa.Integer(),
                  sa.ForeignKey("internal_messages.id")),
        sa.Column("card_json", sa.Text(), server_default=""),
        sa.Column("attachment_name", sa.String(255), server_default=""),
        sa.Column("attachment_path", sa.String(500), server_default=""),
        sa.Column("attachment_mime", sa.String(120), server_default=""),
        sa.Column("attachment_size", sa.Integer(), server_default="0"),
        sa.Column("mentions_json", sa.Text(), server_default="[]"),
        sa.Column("created_at", sa.DateTime()),
    )
    op.create_index("ix_internal_messages_conv", "internal_messages",
                    ["conversation_id", "id"])
    for table in ("companies", "people", "opportunities"):
        op.add_column(table, sa.Column("deleted_at", sa.DateTime()))
    with op.batch_alter_table("notes") as batch:
        batch.add_column(sa.Column("pinned", sa.Boolean(),
                                   server_default=sa.false()))
        batch.add_column(sa.Column("author_user_id", sa.Integer(),
                                   sa.ForeignKey("users.id", name="fk_notes_author_user")))


def downgrade():
    with op.batch_alter_table("notes") as batch:
        batch.drop_column("author_user_id")
        batch.drop_column("pinned")
    for table in ("opportunities", "people", "companies"):
        op.drop_column(table, "deleted_at")
    op.drop_index("ix_internal_messages_conv", table_name="internal_messages")
    op.drop_table("internal_messages")
    op.drop_index("ix_internal_members_user", table_name="internal_members")
    op.drop_table("internal_members")
    op.drop_table("internal_conversations")
    op.drop_table("user_preferences")
    op.drop_table("undo_actions")
    op.drop_table("reply_templates")
    op.drop_index("ix_saved_views_user_page", table_name="saved_views")
    op.drop_table("saved_views")
    op.drop_index("ix_notifications_user_read", table_name="notifications")
    op.drop_table("notifications")
