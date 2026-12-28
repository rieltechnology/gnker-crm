"""WhatsApp QR acquisition outreach queue.

Revision ID: d2e3f4a5b903
Revises: c1d2e3f4a902
"""

import sqlalchemy as sa
from alembic import op

revision = "d2e3f4a5b903"
down_revision = "c1d2e3f4a902"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "whatsapp_qr_outreach",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("site_id", sa.Integer(), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("candidate_id", sa.Integer(), nullable=True),
        sa.Column("company_id", sa.Integer(), nullable=True),
        sa.Column("company_name", sa.String(255), server_default=""),
        sa.Column("peer_phone", sa.String(30), nullable=False),
        sa.Column("peer_name", sa.String(255), server_default=""),
        sa.Column("template_key", sa.String(50), server_default=""),
        sa.Column("body_zh", sa.Text(), server_default=""),
        sa.Column("body_sent", sa.Text(), server_default=""),
        sa.Column("language", sa.String(10), server_default=""),
        sa.Column(
            "status", sa.String(20), server_default="pending"
        ),
        sa.Column("error", sa.Text(), server_default=""),
        sa.Column("opportunity_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("replied_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["site_id"], ["sites.id"]),
        sa.ForeignKeyConstraint(
            ["account_id"], ["whatsapp_qr_accounts.id"]
        ),
        sa.ForeignKeyConstraint(
            ["candidate_id"], ["acquisition_candidates.id"]
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"]),
        sa.ForeignKeyConstraint(
            ["opportunity_id"], ["opportunities.id"]
        ),
    )
    op.create_index(
        "ix_whatsapp_qr_outreach_status",
        "whatsapp_qr_outreach", ["status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_whatsapp_qr_outreach_status",
        table_name="whatsapp_qr_outreach",
    )
    op.drop_table("whatsapp_qr_outreach")
