"""Leads workbench + ICP broadening (2026-12-18).

acquisition_leads.wave: 首波 / 第二波 / 待定, default 待定 so
every existing lead starts unassigned and wave choice stays an
explicit operator decision.
acquisition_candidates.buyer_type: buyer segment from AI
screening （分销商/批发 / 小零售商 / 进口商 / 其他）.
"""

import sqlalchemy as sa
from alembic import op

revision = "b2c3d4e5f6a7"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "acquisition_leads",
        sa.Column("wave", sa.String(20), server_default="待定"),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("buyer_type", sa.String(50), server_default=""),
    )


def downgrade() -> None:
    op.drop_column("acquisition_candidates", "buyer_type")
    op.drop_column("acquisition_leads", "wave")
