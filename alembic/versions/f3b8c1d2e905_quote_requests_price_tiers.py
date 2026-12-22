"""Reviewed auto-quote tables: quote_requests + price_tiers.

Revision ID: f3b8c1d2e905
Revises: e7f1a2b3c904
Create Date: 2026-12-22

Plain varchar status (pending/approved/rejected/quoted), no PG enums.
price_tiers starts EMPTY — no automatic prices until the owner fills it.
"""

revision = "f3b8c1d2e905"
down_revision = "e7f1a2b3c904"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.create_table(
        "quote_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id")),
        sa.Column("person_id", sa.Integer(), sa.ForeignKey("people.id")),
        sa.Column(
            "opportunity_id", sa.Integer(), sa.ForeignKey("opportunities.id")
        ),
        sa.Column("quote_id", sa.Integer(), sa.ForeignKey("quotes.id")),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id")),
        sa.Column("company_name", sa.String(255), server_default=""),
        sa.Column("country", sa.String(100), server_default=""),
        sa.Column("contact_name", sa.String(255), server_default=""),
        sa.Column("email", sa.String(255), server_default=""),
        sa.Column("whatsapp", sa.String(50), server_default=""),
        sa.Column("product_slug", sa.String(255), server_default=""),
        sa.Column("product_name", sa.String(255), server_default=""),
        sa.Column("quantity", sa.Integer()),
        sa.Column("customization_notes", sa.Text(), server_default=""),
        sa.Column("source_page", sa.String(500), server_default=""),
        sa.Column(
            "status", sa.String(20), nullable=False,
            server_default="pending",
        ),
        sa.Column("hints", sa.Text(), server_default=""),
        sa.Column("review_note", sa.Text(), server_default=""),
        sa.Column("reviewed_by_id", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("reviewed_at", sa.DateTime()),
        sa.Column("email_status", sa.String(255), server_default=""),
        sa.Column("whatsapp_status", sa.String(255), server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_quote_requests_status_created", "quote_requests",
        ["status", "created_at"],
    )
    op.create_index("ix_quote_requests_email", "quote_requests", ["email"])
    op.create_table(
        "price_tiers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id")),
        sa.Column("product_slug", sa.String(255), server_default=""),
        sa.Column("product_name", sa.String(255), server_default=""),
        sa.Column("min_qty", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("unit_price", sa.Numeric(14, 2), nullable=False),
        sa.Column("currency", sa.String(3), server_default="USD"),
        sa.Column("oem_note", sa.Text(), server_default=""),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_price_tiers_product", "price_tiers", ["product_id", "min_qty"]
    )
    op.create_index(
        "ix_price_tiers_slug", "price_tiers", ["product_slug", "min_qty"]
    )


def downgrade() -> None:
    op.drop_index("ix_price_tiers_slug", table_name="price_tiers")
    op.drop_index("ix_price_tiers_product", table_name="price_tiers")
    op.drop_table("price_tiers")
    op.drop_index("ix_quote_requests_email", table_name="quote_requests")
    op.drop_index(
        "ix_quote_requests_status_created", table_name="quote_requests"
    )
    op.drop_table("quote_requests")
