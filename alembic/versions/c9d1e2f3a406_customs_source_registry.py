"""Customs source registry state + candidate source refinement.

Revision ID: c9d1e2f3a406
Revises: b8c9d1e2f305
"""

import sqlalchemy as sa
from alembic import op

revision = "c9d1e2f3a406"
down_revision = "b8c9d1e2f305"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "customs_source_states",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("sites.id"),
                  server_default="1", index=True),
        sa.Column("source_key", sa.String(50), nullable=False, unique=True, index=True),
        sa.Column("account_status", sa.String(100), server_default=""),
        sa.Column("last_pulled_at", sa.DateTime()),
        sa.Column("next_due_at", sa.DateTime()),
        sa.Column("last_output_count", sa.Integer(), server_default="0"),
        sa.Column("total_output", sa.Integer(), server_default="0"),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("source", sa.String(100), server_default="", index=True),
    )


def downgrade() -> None:
    op.drop_index("ix_acquisition_candidates_source",
                  table_name="acquisition_candidates")
    op.drop_column("acquisition_candidates", "source")
    op.drop_table("customs_source_states")
