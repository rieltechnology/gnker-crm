"""Proforma invoices + sales contracts (generated from quotes).

Revision ID: 109efcf2818e
Revises: f69ba8dc9e3b
Create Date: 2026-11-29

- document_sequences (kind, year) -> last_no: per-year running numbers
  for PI-YYYY-NNN and GNKER-YYYY-NNN.
- proforma_invoices: pi_number (unique), quote/opportunity links,
  frozen snapshot JSON, created_at.
- sales_contracts: contract_number (unique), quote/opportunity links,
  sign_date, frozen snapshot JSON, created_at.

Plain CREATE TABLE / DROP TABLE, no batch mode, so the migration works
on both SQLite (tests) and Postgres (server).
"""

revision = "109efcf2818e"
down_revision = "f69ba8dc9e3b"
branch_labels = None
depends_on = None


from alembic import op
import sqlalchemy as sa


def upgrade() -> None:
    op.create_table(
        "document_sequences",
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("last_no", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("kind", "year"),
    )
    op.create_table(
        "proforma_invoices",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("pi_number", sa.String(50), nullable=False),
        sa.Column("quote_id", sa.Integer(), nullable=True),
        sa.Column("opportunity_id", sa.Integer(), nullable=True),
        sa.Column("snapshot", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["quote_id"], ["quotes.id"]),
        sa.ForeignKeyConstraint(["opportunity_id"], ["opportunities.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("pi_number"),
    )
    op.create_table(
        "sales_contracts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("contract_number", sa.String(50), nullable=False),
        sa.Column("quote_id", sa.Integer(), nullable=True),
        sa.Column("opportunity_id", sa.Integer(), nullable=True),
        sa.Column("sign_date", sa.Date(), nullable=True),
        sa.Column("snapshot", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["quote_id"], ["quotes.id"]),
        sa.ForeignKeyConstraint(["opportunity_id"], ["opportunities.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("contract_number"),
    )


def downgrade() -> None:
    op.drop_table("sales_contracts")
    op.drop_table("proforma_invoices")
    op.drop_table("document_sequences")
