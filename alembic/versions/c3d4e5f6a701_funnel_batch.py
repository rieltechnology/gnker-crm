"""Funnel batch: templates seed keys, lead temperature/A-B,
opportunity lost-reason/stage timing, quote view tracking.

Revision ID: c3d4e5f6a701
Revises: b2c3d4e5f601
"""

import sqlalchemy as sa
from alembic import op

revision = "c3d4e5f6a701"
down_revision = "b2c3d4e5f601"
branch_labels = None
depends_on = None

COLUMNS = {
    "reply_templates": [
        sa.Column("seed_key", sa.String(80), nullable=False, server_default=""),
        sa.Column("is_builtin", sa.Boolean(), nullable=False, server_default=sa.false()),
    ],
    "acquisition_leads": [
        sa.Column("temperature", sa.String(10), nullable=False, server_default=""),
        sa.Column("temp_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_engaged_at", sa.DateTime(), nullable=True),
        sa.Column("ab_variant", sa.String(1), nullable=False, server_default=""),
    ],
    "outreach_templates": [
        sa.Column("subject_b", sa.String(500), nullable=False, server_default=""),
    ],
    "outreach_sends": [
        sa.Column("ab_variant", sa.String(1), nullable=False, server_default=""),
    ],
    "opportunities": [
        sa.Column("lost_reason", sa.String(100), nullable=False, server_default=""),
        sa.Column("stage_changed_at", sa.DateTime(), nullable=True),
        sa.Column("won_at", sa.DateTime(), nullable=True),
    ],
    "quotes": [
        sa.Column("view_token", sa.String(64), nullable=False, server_default=""),
        sa.Column("view_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_viewed_at", sa.DateTime(), nullable=True),
        sa.Column("last_viewed_at", sa.DateTime(), nullable=True),
    ],
}

INDEXES = [
    ("ix_reply_templates_seed_key", "reply_templates", ["seed_key"]),
    ("ix_acquisition_leads_temperature", "acquisition_leads", ["temperature"]),
    ("ix_quotes_view_token", "quotes", ["view_token"]),
]


def upgrade() -> None:
    for table, columns in COLUMNS.items():
        with op.batch_alter_table(table) as batch:
            for column in columns:
                batch.add_column(column)
    for name, table, cols in INDEXES:
        op.create_index(name, table, cols)
    # Stage timing backfill: updated_at is the best available proxy.
    op.execute(
        "UPDATE opportunities SET stage_changed_at = updated_at "
        "WHERE stage_changed_at IS NULL"
    )
    op.execute(
        "UPDATE opportunities SET won_at = updated_at "
        "WHERE won_at IS NULL AND CAST(stage AS VARCHAR) IN ('WON', '成交')"
    )


def downgrade() -> None:
    for name, table, _cols in INDEXES:
        op.drop_index(name, table_name=table)
    for table, columns in COLUMNS.items():
        with op.batch_alter_table(table) as batch:
            for column in columns:
                batch.drop_column(column.name)
