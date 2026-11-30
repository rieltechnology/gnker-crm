"""Candidate AI deep research (phase 2) — Agnes verdict columns.

Revision ID: 5452c841b869
Revises: a7bc76c900c2
Create Date: 2026-11-30

Adds Agnes deep-research fields to `acquisition_candidates` only
(ADD COLUMN, pure DDL — no data migration, no raw SQL, no bound
parameter reuse):

- `ai_score` (int, nullable): Agnes fit score 0-100.
- `ai_fit` (VARCHAR): likely_distributor / unclear / not_fit.
- `ai_reason` (Text): two or three sentences in Chinese.
- `ai_contact_email` (VARCHAR): an email literally on the pages.
- `ai_engine` (VARCHAR): which engine produced the verdict
  ("agnes" / "deepseek") — for precision-test comparison.
- `ai_analysis` (Text): the whole Agnes JSON verdict as a string
  (fit, score, company_name, country, contact_email,
  products_found, b2b_signals, evidence, risks, reason).
- `ai_pages_checked` (int, nullable): pages crawled (max 5).
- `ai_screened_at` (DateTime, nullable): set only on a successful
  screening; stays NULL on failure so a later run retries.

The verdict is a proposal for the human reviewer: Agnes only
judges the fetched page text — it cannot verify email
deliverability or live stock, and a JS-rendered site yields very
little text.
"""

revision = "5452c841b869"
down_revision = "a7bc76c900c2"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column(
        "acquisition_candidates",
        sa.Column("ai_score", sa.Integer(), nullable=True),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("ai_fit", sa.String(20), server_default=""),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("ai_reason", sa.Text(), server_default=""),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("ai_contact_email", sa.String(255), server_default=""),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("ai_engine", sa.String(20), server_default=""),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("ai_analysis", sa.Text(), server_default=""),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("ai_pages_checked", sa.Integer(), nullable=True),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("ai_screened_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("acquisition_candidates", "ai_screened_at")
    op.drop_column("acquisition_candidates", "ai_pages_checked")
    op.drop_column("acquisition_candidates", "ai_analysis")
    op.drop_column("acquisition_candidates", "ai_engine")
    op.drop_column("acquisition_candidates", "ai_contact_email")
    op.drop_column("acquisition_candidates", "ai_reason")
    op.drop_column("acquisition_candidates", "ai_fit")
    op.drop_column("acquisition_candidates", "ai_score")
