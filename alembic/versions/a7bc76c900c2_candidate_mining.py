"""Candidate mining (phase 2, free route) — review queue for
search-discovered prospects.

Revision ID: a7bc76c900c2
Revises: 9321fffbe795
Create Date: 2026-11-30

New table only — no existing table is touched:

- `acquisition_candidates`: one row per company found by the daily
  scheduled web search (company_name, website, country, city,
  source_query, snippet, score, status, discovered_at, reviewed_at,
  notes). Status is a plain VARCHAR (pending/approved/rejected/
  imported), not a Postgres enum — same rule as the phase-1 tables.
  The dedup key is the normalized domain (lowercase, no www., no
  trailing slash), enforced in the service layer, not the DB.

Candidates always land in a review queue; nothing is auto-imported
and no mail is ever sent from mining. Approval reuses the phase-1
import logic (Company + Person + Opportunity at 询盘 stage).

Plain DDL via op.create_table — no batch mode needed on either
SQLite (tests) or Postgres (server), and no data migration. No raw
SQL and no bound-parameter reuse (the AmbiguousParameter pitfall from
the docs-folders migration).
"""

revision = "a7bc76c900c2"
down_revision = "9321fffbe795"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.create_table(
        "acquisition_candidates",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_name", sa.String(255), nullable=False),
        sa.Column("website", sa.String(255), server_default=""),
        sa.Column("country", sa.String(100), server_default=""),
        sa.Column("city", sa.String(100), server_default=""),
        sa.Column("source_query", sa.String(500), server_default=""),
        sa.Column("snippet", sa.Text(), server_default=""),
        sa.Column("score", sa.Integer(), server_default="0"),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("discovered_at", sa.DateTime(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("notes", sa.Text(), server_default=""),
    )
    op.create_index(
        "ix_acquisition_candidates_status", "acquisition_candidates", ["status"]
    )
    op.create_index(
        "ix_acquisition_candidates_website", "acquisition_candidates", ["website"]
    )


def downgrade() -> None:
    op.drop_index(
        "ix_acquisition_candidates_website", table_name="acquisition_candidates"
    )
    op.drop_index(
        "ix_acquisition_candidates_status", table_name="acquisition_candidates"
    )
    op.drop_table("acquisition_candidates")
