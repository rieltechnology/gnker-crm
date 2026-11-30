"""Per-platform AI listing copy for sourcing items.

Revision ID: dbbf58ed2646
Revises: 4990e51b1e11
Create Date: 2026-11-30

New table `sourcing_platform_copies`: one row per (sourcing item,
target platform), mirroring `sourcing_platform_prices`. The row holds
the APPROVED copy in its main fields; a re-generation while an
approved copy exists stores the new version in the draft_* fields so
the approved copy is never overwritten before a human approves the
new draft. Pure DDL, no data migration.
"""

revision = "dbbf58ed2646"
down_revision = "4990e51b1e11"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.create_table(
        "sourcing_platform_copies",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("sourcing_item_id", sa.Integer(), nullable=False),
        sa.Column("platform", sa.String(50), nullable=False),
        sa.Column("title", sa.String(500), nullable=False, server_default=""),
        sa.Column("bullets_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("attributes_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("model", sa.String(100), nullable=False, server_default=""),
        sa.Column("draft_title", sa.String(500), nullable=False, server_default=""),
        sa.Column(
            "draft_bullets_json", sa.Text(), nullable=False, server_default="[]"
        ),
        sa.Column(
            "draft_description", sa.Text(), nullable=False, server_default=""
        ),
        sa.Column(
            "draft_attributes_json", sa.Text(), nullable=False, server_default="{}"
        ),
        sa.Column("draft_model", sa.String(100), nullable=False, server_default=""),
        sa.Column("draft_created_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["sourcing_item_id"], ["sourcing_items.id"]
        ),
        sa.UniqueConstraint(
            "sourcing_item_id", "platform", name="uq_item_platform_copy"
        ),
    )


def downgrade() -> None:
    op.drop_table("sourcing_platform_copies")
