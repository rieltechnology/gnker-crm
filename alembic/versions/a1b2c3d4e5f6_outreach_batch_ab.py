"""Outreach batch A+B (2026-12-18): per-lead first-email override,
bounce handling, screening retry state.

- acquisition_leads: custom_subject/custom_body (tailored step-1
  email), email_invalid (set on bounce).
- acquisition_candidates: custom_subject/custom_body (drafted
  before approval, carried to the lead), screen_attempts /
  screen_next_retry_at / screen_blocked_reason (queue skip with
  backoff so anti-bot-blocked sites cannot stall screening).
- outreach_sequences: pause_reason ("bounce" for automatic
  bounce pauses).
- outreach_sends: bounced_at (delivery-status match time).

All additions are nullable/defaulted; downgrade drops them.
"""

import sqlalchemy as sa
from alembic import op

revision = "a1b2c3d4e5f6"
down_revision = "f1a2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "acquisition_leads",
        sa.Column("custom_subject", sa.String(500), server_default=""),
    )
    op.add_column(
        "acquisition_leads",
        sa.Column("custom_body", sa.Text(), server_default=""),
    )
    op.add_column(
        "acquisition_leads",
        sa.Column("email_invalid", sa.Boolean(), server_default=sa.false()),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("custom_subject", sa.String(500), server_default=""),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("custom_body", sa.Text(), server_default=""),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("screen_attempts", sa.Integer(), server_default="0"),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("screen_next_retry_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "acquisition_candidates",
        sa.Column("screen_blocked_reason", sa.String(255), server_default=""),
    )
    op.add_column(
        "outreach_sequences",
        sa.Column("pause_reason", sa.String(100), server_default=""),
    )
    op.add_column(
        "outreach_sends",
        sa.Column("bounced_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("outreach_sends", "bounced_at")
    op.drop_column("outreach_sequences", "pause_reason")
    op.drop_column("acquisition_candidates", "screen_blocked_reason")
    op.drop_column("acquisition_candidates", "screen_next_retry_at")
    op.drop_column("acquisition_candidates", "screen_attempts")
    op.drop_column("acquisition_candidates", "custom_body")
    op.drop_column("acquisition_candidates", "custom_subject")
    op.drop_column("acquisition_leads", "email_invalid")
    op.drop_column("acquisition_leads", "custom_body")
    op.drop_column("acquisition_leads", "custom_subject")
