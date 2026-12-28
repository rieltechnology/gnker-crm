"""Official WhatsApp message translation cache + Chinese original.

Revision ID: c1d2e3f4a902
Revises: a7c9d1e3f501
"""

import sqlalchemy as sa
from alembic import op

revision = "c1d2e3f4a902"
down_revision = "a7c9d1e3f501"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "whatsapp_messages",
        sa.Column("body_zh", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "whatsapp_messages",
        sa.Column(
            "original_body", sa.Text(), nullable=False, server_default=""
        ),
    )


def downgrade() -> None:
    op.drop_column("whatsapp_messages", "original_body")
    op.drop_column("whatsapp_messages", "body_zh")
