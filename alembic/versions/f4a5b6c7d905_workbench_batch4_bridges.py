"""Workbench batch4 bridges: candidate -> company/opportunity,
quote lifecycle status, sample -> product.

Revision ID: f4a5b6c7d905
Revises: e3f4a5b6c904
"""

import sqlalchemy as sa
from alembic import op

revision = "f4a5b6c7d905"
down_revision = "e3f4a5b6c904"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Candidate approval bridge (nullable: pending + legacy rows).
    with op.batch_alter_table("acquisition_candidates") as batch:
        batch.add_column(sa.Column("company_id", sa.Integer(), nullable=True))
        batch.add_column(
            sa.Column("opportunity_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_acquisition_candidates_company_id", "companies",
            ["company_id"], ["id"])
        batch.create_foreign_key(
            "fk_acquisition_candidates_opportunity_id", "opportunities",
            ["opportunity_id"], ["id"])
    op.create_index(
        "ix_acquisition_candidates_company_id",
        "acquisition_candidates", ["company_id"])
    op.create_index(
        "ix_acquisition_candidates_opportunity_id",
        "acquisition_candidates", ["opportunity_id"])

    # Quote lifecycle. Backfill honestly: a share link that was
    # opened proves "viewed"; everything else is "draft" because
    # sending was never recorded (staff can correct in the UI).
    op.add_column(
        "quotes",
        sa.Column("status", sa.String(20), nullable=False,
                  server_default="draft"))
    op.add_column("quotes", sa.Column("sent_at", sa.DateTime(), nullable=True))
    op.add_column(
        "quotes", sa.Column("status_at", sa.DateTime(), nullable=True))
    op.create_index("ix_quotes_status", "quotes", ["status"])
    op.execute(
        "UPDATE quotes SET status = 'viewed', status_at = first_viewed_at "
        "WHERE first_viewed_at IS NOT NULL"
    )

    # Sample -> catalogue product (nullable: manual samples keep
    # only the free-text product_name).
    with op.batch_alter_table("samples") as batch:
        batch.add_column(sa.Column("product_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_samples_product_id", "products", ["product_id"], ["id"])
    op.create_index("ix_samples_product_id", "samples", ["product_id"])


def downgrade() -> None:
    op.drop_index("ix_samples_product_id", table_name="samples")
    with op.batch_alter_table("samples") as batch:
        batch.drop_constraint("fk_samples_product_id", type_="foreignkey")
        batch.drop_column("product_id")

    op.drop_index("ix_quotes_status", table_name="quotes")
    op.drop_column("quotes", "status_at")
    op.drop_column("quotes", "sent_at")
    op.drop_column("quotes", "status")

    op.drop_index(
        "ix_acquisition_candidates_opportunity_id",
        table_name="acquisition_candidates")
    op.drop_index(
        "ix_acquisition_candidates_company_id",
        table_name="acquisition_candidates")
    with op.batch_alter_table("acquisition_candidates") as batch:
        batch.drop_constraint(
            "fk_acquisition_candidates_opportunity_id", type_="foreignkey")
        batch.drop_constraint(
            "fk_acquisition_candidates_company_id", type_="foreignkey")
        batch.drop_column("opportunity_id")
        batch.drop_column("company_id")
