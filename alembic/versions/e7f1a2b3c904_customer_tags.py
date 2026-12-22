"""Customer tags table for the shared profile rail.

Revision ID: e7f1a2b3c904
Revises: c9d8e7f6a501
Create Date: 2026-12-22

customer_tags: free-form internal labels on a company or a person,
shown/edited in the WhatsApp / mail / Messenger profile rail.
Plain int/varchar columns only (no Postgres enums).
"""

revision = "e7f1a2b3c904"
down_revision = "c9d8e7f6a501"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.create_table(
        "customer_tags",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("companies.id"),
            nullable=True,
        ),
        sa.Column(
            "person_id",
            sa.Integer(),
            sa.ForeignKey("people.id"),
            nullable=True,
        ),
        sa.Column("name", sa.String(50), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "company_id", "name", name="uq_customer_tag_company"
        ),
        sa.UniqueConstraint("person_id", "name", name="uq_customer_tag_person"),
    )
    op.create_index(
        "ix_customer_tags_company", "customer_tags", ["company_id"]
    )
    op.create_index("ix_customer_tags_person", "customer_tags", ["person_id"])


def downgrade() -> None:
    op.drop_index("ix_customer_tags_person", table_name="customer_tags")
    op.drop_index("ix_customer_tags_company", table_name="customer_tags")
    op.drop_table("customer_tags")
