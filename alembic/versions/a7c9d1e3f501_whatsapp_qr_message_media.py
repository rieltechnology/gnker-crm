"""WhatsApp QR message image media_path + AI translation columns.

Outgoing images sent from the QR phone frames are stored under
uploads_dir (whatsapp-qr/<account_id>/...) and the relative path
lands here so the bubble can render the picture; body_text holds
the caption. Plain varchar, no enum.

Revision ID: a7c9d1e3f501
Revises: f9b2c3d4e901
"""

import sqlalchemy as sa
from alembic import op

revision = "a7c9d1e3f501"
down_revision = "f9b2c3d4e901"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "whatsapp_qr_messages",
        sa.Column(
            "media_path", sa.String(500),
            nullable=False, server_default="",
        ),
    )
    op.add_column(
        "whatsapp_qr_messages",
        sa.Column(
            "body_zh", sa.Text(), nullable=False, server_default="",
        ),
    )
    op.add_column(
        "whatsapp_qr_messages",
        sa.Column(
            "original_body", sa.Text(),
            nullable=False, server_default="",
        ),
    )
    op.add_column(
        "whatsapp_qr_conversations",
        sa.Column(
            "language", sa.String(10),
            nullable=False, server_default="",
        ),
    )


def downgrade() -> None:
    op.drop_column("whatsapp_qr_conversations", "language")
    op.drop_column("whatsapp_qr_messages", "original_body")
    op.drop_column("whatsapp_qr_messages", "body_zh")
    op.drop_column("whatsapp_qr_messages", "media_path")
