"""Buyer address on quotes + handwritten SKU on quote line items.

Revision ID: f69ba8dc9e3b
Revises: 0bceb6f3f6cc
Create Date: 2026-11-29

- Quote.buyer_address (Text): per-order buyer address, printed as the
  Address row of the PDF buyer block; empty = the row is hidden.
- QuoteLineItem.sku (String(100)): SKU / model for a line, handwritten
  on manual rows; the PDF falls back to the linked product's SKU when
  empty.

Both columns are nullable (plain ADD/DROP COLUMN, no batch mode), so
the migration works on both SQLite (tests) and Postgres (server).
"""

revision = "f69ba8dc9e3b"
down_revision = "0bceb6f3f6cc"
branch_labels = None
depends_on = None


from alembic import op
import sqlalchemy as sa


def upgrade() -> None:
    op.add_column("quotes", sa.Column("buyer_address", sa.Text(), nullable=True))
    op.add_column(
        "quote_line_items", sa.Column("sku", sa.String(100), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("quote_line_items", "sku")
    op.drop_column("quotes", "buyer_address")
