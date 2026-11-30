"""App settings key/value store (workbench search-source API keys).

Revision ID: 903028129261
Revises: 5452c841b869
Create Date: 2026-11-30

Creates `app_settings` only (CREATE TABLE, pure DDL — no data
migration, no raw SQL):

- `key` (VARCHAR(100), primary key): e.g. serper_api_key.
- `value` (Text): the stored value, plain text.
- `updated_at` (DateTime, nullable): last write.

Only three keys are written today — serper_api_key,
serper_api_key_2, brave_api_key — see
app/services/app_settings.py. The table is deliberately generic so
later settings can reuse it without another migration.
"""

revision = "903028129261"
down_revision = "5452c841b869"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(100), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False, server_default=""),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("app_settings")
