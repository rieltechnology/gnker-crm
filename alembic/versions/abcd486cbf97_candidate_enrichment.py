"""Customs enrichment fields on acquisition candidates.

Revision ID: abcd486cbf97
Revises: dbbf58ed2646
Create Date: 2026-11-30

Five columns on `acquisition_candidates` for the customs
enrichment pipeline: the best email found for a high-fit
candidate (enrich_email), whether Hunter verified it
(enrich_status: verified / unverified / accept_all / failed),
where it came from (enrich_source: site / hunter / pattern /
ai), when it was verified, and a JSON notes blob (sources,
Hunter score, public LinkedIn links found by search, errors).
Pure DDL, no data migration.
"""

revision = "abcd486cbf97"
down_revision = "dbbf58ed2646"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column(
        "acquisition_candidates",
        sa.Column("enrich_email", sa.String(255), nullable=False, server_default=""),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("enrich_status", sa.String(20), nullable=False, server_default=""),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("enrich_source", sa.String(50), nullable=False, server_default=""),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("enrich_verified_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("enrich_notes", sa.Text(), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("acquisition_candidates", "enrich_notes")
    op.drop_column("acquisition_candidates", "enrich_verified_at")
    op.drop_column("acquisition_candidates", "enrich_source")
    op.drop_column("acquisition_candidates", "enrich_status")
    op.drop_column("acquisition_candidates", "enrich_email")
