"""performance indexes for pipeline/mail/task hot paths

Revision ID: c7d2f5a91b03
Revises: b8e4f2a6c913
Create Date: 2026-12-16

The first tables shipped with primary keys only. These indexes cover
the queries the pipeline home, board, task lists, and mail inbox run
on every load, so they stay fast as messages and deals accumulate:

- opportunities: stuck-deal scan (stage + updated_at), company pages
- quotes/samples: per-opportunity lookups on the detail page
- tasks: follow-ups by linked record; open lists by status/due date
- messages: inbox/folder listings, thread grouping, received order
- people/notes: per-company and per-opportunity timelines

Index names match the model metadata (index=True / Index(...)), so
create_all on a fresh database and this migration converge.
"""

revision = "c7d2f5a91b03"
down_revision = "b8e4f2a6c913"
branch_labels = None
depends_on = None


from alembic import op

INDEXES = [
    ("ix_opportunities_stage_updated", "opportunities", ["stage", "updated_at"]),
    ("ix_opportunities_company_id", "opportunities", ["company_id"]),
    ("ix_quotes_opportunity_id", "quotes", ["opportunity_id"]),
    ("ix_samples_opportunity_id", "samples", ["opportunity_id"]),
    ("ix_tasks_related", "tasks", ["related_type", "related_id"]),
    ("ix_tasks_status_due", "tasks", ["status", "due_date"]),
    ("ix_messages_account_folder", "messages", ["account_id", "folder", "is_deleted"]),
    ("ix_messages_thread", "messages", ["thread_id"]),
    ("ix_messages_received", "messages", ["received_at"]),
    ("ix_people_company_id", "people", ["company_id"]),
    ("ix_notes_company_id", "notes", ["company_id"]),
    ("ix_notes_opportunity_id", "notes", ["opportunity_id"]),
]


def upgrade() -> None:
    for name, table, columns in INDEXES:
        op.create_index(name, table, columns)


def downgrade() -> None:
    for name, table, _columns in reversed(INDEXES):
        op.drop_index(name, table_name=table)
