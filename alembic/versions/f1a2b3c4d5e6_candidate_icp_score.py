"""candidate ICP score columns

Revision ID: f1a2b3c4d5e6
Revises: e5b2c8f41a07
Create Date: 2026-12-17

Adds acquisition_candidates.icp_score + icp_breakdown for the
built-in ICP acquisition engine (app.services.icp). Existing rows
start at 0 and are rescored by the pipeline on its first pass.
"""

revision = "f1a2b3c4d5e6"
down_revision = "e5b2c8f41a07"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column(
        "acquisition_candidates",
        sa.Column("icp_score", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("icp_breakdown", sa.Text(), nullable=False, server_default=""),
    )
    op.create_index(
        "ix_acquisition_candidates_icp_score",
        "acquisition_candidates",
        ["icp_score"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_acquisition_candidates_icp_score",
        table_name="acquisition_candidates",
    )
    op.drop_column("acquisition_candidates", "icp_breakdown")
    op.drop_column("acquisition_candidates", "icp_score")
