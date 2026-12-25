"""Customs source last auto-pull summary (Comext aggregate ranking).

Revision ID: d0e2f3a4b507
Revises: c9d1e2f3a406
"""

import sqlalchemy as sa
from alembic import op

revision = "d0e2f3a4b507"
down_revision = "c9d1e2f3a406"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "customs_source_states",
        sa.Column("last_summary", sa.Text(), server_default=""),
    )


def downgrade() -> None:
    op.drop_column("customs_source_states", "last_summary")
