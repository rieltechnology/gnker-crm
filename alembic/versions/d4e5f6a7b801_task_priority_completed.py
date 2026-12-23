"""Task priority + completed_at (board/tasks redesign).

Revision ID: d4e5f6a7b801
Revises: c3d4e5f6a701
"""
import sqlalchemy as sa
from alembic import op

revision = "d4e5f6a7b801"
down_revision = "c3d4e5f6a701"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column(
        "priority", sa.String(10), nullable=False, server_default="normal"))
    op.add_column("tasks", sa.Column("completed_at", sa.DateTime()))


def downgrade() -> None:
    op.drop_column("tasks", "completed_at")
    op.drop_column("tasks", "priority")
