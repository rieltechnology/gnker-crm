"""Acquisition module (outbound B2B lead generation, phase 1 pilot).

Revision ID: 9321fffbe795
Revises: 7a56330ea40d
Create Date: 2026-11-29

New tables only — no existing table is touched:

- `acquisition_leads`: imported prospect companies (company, country,
  city, website, type, source tag, lead_score, status, contact email,
  import batch, links to the CRM Company/Person/Opportunity created at
  import-confirm time).
- `outreach_templates`: the 3-step cold-outreach email templates
  (step, subject, body, delay_days). Seeded in code by
  ensure_templates(), not here — the migration stays pure DDL.
- `outreach_sequences`: one row per lead (unique lead_id): status
  (active/paused/replied/completed), current_step (next step to send),
  next_send_at, started/completed/replied timestamps.
- `outreach_sends`: one row per planned/actual step send (step,
  planned_at, sent_at, message_id -> messages.id, status, error).

Status columns are plain VARCHAR, not Postgres enums (the values are
compared as strings everywhere; a native enum only adds the
label-vs-value trap that bit the WhatsApp unread badge).

Plain DDL via op.create_table — no batch mode needed on either SQLite
(tests) or Postgres (server), and no data migration.
"""

revision = "9321fffbe795"
down_revision = "7a56330ea40d"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.create_table(
        "acquisition_leads",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_name", sa.String(255), nullable=False),
        sa.Column("country", sa.String(100), server_default=""),
        sa.Column("city", sa.String(100), server_default=""),
        sa.Column("website", sa.String(255), server_default=""),
        sa.Column("lead_type", sa.String(100), server_default=""),
        sa.Column("source", sa.String(100), server_default=""),
        sa.Column("lead_score", sa.Integer(), server_default="0"),
        sa.Column("status", sa.String(20), nullable=False, server_default="new"),
        sa.Column("contact_name", sa.String(255), server_default=""),
        sa.Column("contact_email", sa.String(255), server_default=""),
        sa.Column("notes", sa.Text(), server_default=""),
        sa.Column("batch", sa.String(100), server_default=""),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id")),
        sa.Column("person_id", sa.Integer(), sa.ForeignKey("people.id")),
        sa.Column("opportunity_id", sa.Integer(), sa.ForeignKey("opportunities.id")),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_acquisition_leads_status", "acquisition_leads", ["status"])
    op.create_index("ix_acquisition_leads_source", "acquisition_leads", ["source"])
    op.create_index("ix_acquisition_leads_batch", "acquisition_leads", ["batch"])
    op.create_index(
        "ix_acquisition_leads_contact_email", "acquisition_leads", ["contact_email"]
    )

    op.create_table(
        "outreach_templates",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(50), nullable=False, unique=True),
        sa.Column("step", sa.Integer(), nullable=False),
        sa.Column("subject", sa.String(500), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("delay_days", sa.Integer(), server_default="0"),
        sa.Column("is_active", sa.Boolean(), server_default="1"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("step", name="uq_outreach_template_step"),
    )

    op.create_table(
        "outreach_sequences",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("lead_id", sa.Integer(), sa.ForeignKey("acquisition_leads.id"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("current_step", sa.Integer(), server_default="1"),
        sa.Column("next_send_at", sa.DateTime(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("replied_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("lead_id", name="uq_outreach_sequence_lead"),
    )

    op.create_table(
        "outreach_sends",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("sequence_id", sa.Integer(), sa.ForeignKey("outreach_sequences.id"), nullable=False),
        sa.Column("step", sa.Integer(), nullable=False),
        sa.Column("planned_at", sa.DateTime(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("message_id", sa.Integer(), sa.ForeignKey("messages.id")),
        sa.Column("status", sa.String(20), server_default="pending"),
        sa.Column("error", sa.Text(), server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_outreach_sends_sequence", "outreach_sends", ["sequence_id"])
    op.create_index("ix_outreach_sends_status", "outreach_sends", ["status"])


def downgrade() -> None:
    op.drop_index("ix_outreach_sends_status", table_name="outreach_sends")
    op.drop_index("ix_outreach_sends_sequence", table_name="outreach_sends")
    op.drop_table("outreach_sends")
    op.drop_table("outreach_sequences")
    op.drop_table("outreach_templates")
    op.drop_index("ix_acquisition_leads_contact_email", table_name="acquisition_leads")
    op.drop_index("ix_acquisition_leads_batch", table_name="acquisition_leads")
    op.drop_index("ix_acquisition_leads_source", table_name="acquisition_leads")
    op.drop_index("ix_acquisition_leads_status", table_name="acquisition_leads")
    op.drop_table("acquisition_leads")
