"""WordPress sync for product assets (Phase 2).

Revision ID: d2f7a91c4b03
Revises: c4a91f2e8b73
Create Date: 2026-12-11

Adds the WP media-library binding to ``product_assets``
(wp_media_id / wp_media_url / wp_synced_at — the idempotency record
for media uploads) and the ``wp_sync_log`` operation-log table.
action/status are plain varchars, so no Postgres enum types are
created here.
"""

revision = "d2f7a91c4b03"
down_revision = "c4a91f2e8b73"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column(
        "product_assets", sa.Column("wp_media_id", sa.Integer(), nullable=True)
    )
    op.add_column(
        "product_assets",
        sa.Column(
            "wp_media_url", sa.String(1000), nullable=False, server_default=""
        ),
    )
    op.add_column(
        "product_assets",
        sa.Column("wp_synced_at", sa.DateTime(), nullable=True),
    )

    op.create_table(
        "wp_sync_log",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "product_id", sa.Integer(),
            sa.ForeignKey("products.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "action", sa.String(50), nullable=False,
            server_default="publish",
        ),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "user_id", sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_wp_sync_log_product_created", "wp_sync_log",
        ["product_id", "created_at"],
    )
    op.create_index("ix_wp_sync_log_status", "wp_sync_log", ["status"])


def downgrade() -> None:
    op.drop_index("ix_wp_sync_log_status", table_name="wp_sync_log")
    op.drop_index(
        "ix_wp_sync_log_product_created", table_name="wp_sync_log"
    )
    op.drop_table("wp_sync_log")
    op.drop_column("product_assets", "wp_synced_at")
    op.drop_column("product_assets", "wp_media_url")
    op.drop_column("product_assets", "wp_media_id")
