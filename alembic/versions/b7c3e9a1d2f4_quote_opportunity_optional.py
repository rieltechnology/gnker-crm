"""quotes.opportunity_id becomes nullable

Revision ID: b7c3e9a1d2f4
Revises: 0bade01e37a4
Create Date: 2026-11-29

A quote may be opened without an opportunity (user decision 2026-11-29):
the form's opportunity select is optional, the API accepts a missing
opportunity_id, and the detail page / PDF already render "—" for the
missing opportunity / customer. Batch mode so the alter works on both
SQLite (tests) and Postgres (server).
"""

revision = "b7c3e9a1d2f4"
down_revision = "0bade01e37a4"
branch_labels = None
depends_on = None


from alembic import op
import sqlalchemy as sa


def upgrade() -> None:
    with op.batch_alter_table("quotes") as batch_op:
        batch_op.alter_column("opportunity_id", nullable=True)


def downgrade() -> None:
    # Fails if any quote has a NULL opportunity_id; delete or link those
    # rows before downgrading.
    with op.batch_alter_table("quotes") as batch_op:
        batch_op.alter_column("opportunity_id", nullable=False)
