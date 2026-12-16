"""opportunity source channel + backfill known channels

Revision ID: e5b2c8f41a07
Revises: c7d2f5a91b03
Create Date: 2026-12-16

Adds opportunities.source (where the deal came from) so reports can
show a per-channel funnel. Existing rows are backfilled from their
titles where the channel is unambiguous: TradeKey RFQ inquiries and
the cold-email record. Everything else stays "" （未标注）.
"""

revision = "e5b2c8f41a07"
down_revision = "c7d2f5a91b03"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column(
        "opportunities",
        sa.Column("source", sa.String(50), nullable=False, server_default=""),
    )
    op.execute(
        "UPDATE opportunities SET source = 'TradeKey' "
        "WHERE source = '' AND title LIKE '%TradeKey%'"
    )
    op.execute(
        "UPDATE opportunities SET source = '开发信' "
        "WHERE source = '' AND title LIKE '开发信%'"
    )


def downgrade() -> None:
    op.drop_column("opportunities", "source")
