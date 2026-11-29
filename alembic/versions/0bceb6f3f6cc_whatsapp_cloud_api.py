"""WhatsApp Business Platform (Cloud API) tables.

Revision ID: 0bceb6f3f6cc
Revises: d8f3a1c5e907
Create Date: 2026-11-29

Four new tables (whatsapp_accounts, whatsapp_messages,
whatsapp_templates, whatsapp_webhook_events). Plain CREATE TABLE /
DROP TABLE — works on both SQLite (tests) and Postgres (server).

The messages direction reuses the mail module's MessageDirection
enum: the Postgres enum type "messagedirection" already exists from
the mail `messages` table, so create_type=False here — creating it
again would fail on the server.
"""

revision = "0bceb6f3f6cc"
down_revision = "d8f3a1c5e907"
branch_labels = None
depends_on = None


from alembic import op
import sqlalchemy as sa


def upgrade() -> None:
    op.create_table(
        "whatsapp_accounts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("phone_number", sa.String(length=30), nullable=False),
        sa.Column("display_phone_number", sa.String(length=50), nullable=False, server_default=""),
        sa.Column("phone_number_id", sa.String(length=100), nullable=False),
        sa.Column("waba_id", sa.String(length=100), nullable=False, server_default=""),
        sa.Column("display_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("name_status", sa.String(length=50), nullable=False, server_default=""),
        sa.Column("new_display_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("new_name_status", sa.String(length=50), nullable=False, server_default=""),
        sa.Column("code_verification_status", sa.String(length=50), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=50), nullable=False, server_default=""),
        sa.Column("credentials_encrypted", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_sync_at", sa.DateTime(), nullable=True),
        sa.Column("last_sync_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("phone_number"),
        sa.UniqueConstraint("phone_number_id"),
    )
    op.create_table(
        "whatsapp_messages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.String(length=255), nullable=True),
        sa.Column(
            "direction",
            sa.Enum("incoming", "outgoing", name="messagedirection", create_type=False),
            nullable=False,
        ),
        sa.Column("wa_id", sa.String(length=30), nullable=False, server_default=""),
        sa.Column("customer_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("body_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("msg_type", sa.String(length=30), nullable=False, server_default="text"),
        sa.Column("media_id", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("media_mime", sa.String(length=100), nullable=False, server_default=""),
        sa.Column("media_path", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("template_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("template_language", sa.String(length=20), nullable=False, server_default=""),
        sa.Column("category", sa.String(length=30), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=30), nullable=False, server_default="received"),
        sa.Column("status_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("company_id", sa.Integer(), nullable=True),
        sa.Column("person_id", sa.Integer(), nullable=True),
        sa.Column("reply_to_provider_id", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("received_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["whatsapp_accounts.id"]),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"]),
        sa.ForeignKeyConstraint(["person_id"], ["people.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "account_id", "provider_id", name="uq_whatsapp_message_account_provider"
        ),
    )
    op.create_table(
        "whatsapp_templates",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("meta_template_id", sa.String(length=100), nullable=False, server_default=""),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("language", sa.String(length=20), nullable=False, server_default="en_US"),
        sa.Column("category", sa.String(length=30), nullable=False, server_default=""),
        sa.Column("components_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("status", sa.String(length=50), nullable=False, server_default=""),
        sa.Column("quality_score", sa.String(length=50), nullable=False, server_default=""),
        sa.Column("last_synced_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["whatsapp_accounts.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "account_id", "name", "language",
            name="uq_whatsapp_template_account_name_lang",
        ),
    )
    op.create_table(
        "whatsapp_webhook_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("event_type", sa.String(length=50), nullable=False, server_default="unknown"),
        sa.Column("wamid", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("payload_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("processed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["whatsapp_accounts.id"]),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("whatsapp_webhook_events")
    op.drop_table("whatsapp_templates")
    op.drop_table("whatsapp_messages")
    op.drop_table("whatsapp_accounts")
