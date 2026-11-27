"""add users and mail extensions

Revision ID: 558761140926
Revises: 5a008570f777
Create Date: 2026-11-27 16:15:45.961463

Phase 3: login users + mail account credential storage + message threading
and soft-delete columns.

Every NOT NULL column added to a non-empty table carries a server_default
(the lesson from the previous batch: an ALTER ADD COLUMN without a default
fails on a table that already has rows). Batch mode is used so the same
migration runs on SQLite (table rebuild) and Postgres (plain ALTERs).
"""

revision = "558761140926"
down_revision = "5a008570f777"
branch_labels = None
depends_on = None


from alembic import op
import sqlalchemy as sa


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=False),
        sa.Column("role", sa.Enum("ADMIN", "MEMBER", name="userrole"), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
    )
    with op.batch_alter_table("mail_accounts", recreate="always") as batch_op:
        batch_op.add_column(
            sa.Column("credentials_encrypted", sa.Text(), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column("gmail_history_id", sa.String(length=255), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column("sync_state", sa.Text(), nullable=False, server_default="{}")
        )
        batch_op.add_column(sa.Column("last_sync_at", sa.DateTime(), nullable=True))
        batch_op.add_column(
            sa.Column("last_sync_error", sa.Text(), nullable=False, server_default="")
        )
    with op.batch_alter_table("messages", recreate="always") as batch_op:
        batch_op.add_column(sa.Column("provider_id", sa.String(length=255), nullable=True))
        batch_op.add_column(
            sa.Column("cc", sa.String(length=1000), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column("body_html", sa.Text(), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(
            sa.Column("message_id_header", sa.String(length=255), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column("in_reply_to", sa.String(length=255), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column("references_header", sa.Text(), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column("attachments_json", sa.Text(), nullable=False, server_default="[]")
        )
        batch_op.add_column(sa.Column("company_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("person_id", sa.Integer(), nullable=True))
        batch_op.create_unique_constraint(
            "uq_message_account_provider", ["account_id", "provider_id"]
        )
        batch_op.create_foreign_key(
            "fk_messages_company_id", "companies", ["company_id"], ["id"]
        )
        batch_op.create_foreign_key(
            "fk_messages_person_id", "people", ["person_id"], ["id"]
        )


def downgrade() -> None:
    with op.batch_alter_table("messages", recreate="always") as batch_op:
        batch_op.drop_constraint("fk_messages_person_id", type_="foreignkey")
        batch_op.drop_constraint("fk_messages_company_id", type_="foreignkey")
        batch_op.drop_constraint("uq_message_account_provider", type_="unique")
        batch_op.drop_column("person_id")
        batch_op.drop_column("company_id")
        batch_op.drop_column("attachments_json")
        batch_op.drop_column("references_header")
        batch_op.drop_column("in_reply_to")
        batch_op.drop_column("message_id_header")
        batch_op.drop_column("is_deleted")
        batch_op.drop_column("body_html")
        batch_op.drop_column("cc")
        batch_op.drop_column("provider_id")
    with op.batch_alter_table("mail_accounts", recreate="always") as batch_op:
        batch_op.drop_column("last_sync_error")
        batch_op.drop_column("last_sync_at")
        batch_op.drop_column("sync_state")
        batch_op.drop_column("gmail_history_id")
        batch_op.drop_column("credentials_encrypted")
    op.drop_table("users")
