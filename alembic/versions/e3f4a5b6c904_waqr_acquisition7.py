"""WhatsApp acquisition 7: pre-check, warm-up, A/B, timezone
window, intent grading, circuit breaker, candidate harvest.

Revision ID: e3f4a5b6c904
Revises: d2e3f4a5b903
"""

import sqlalchemy as sa
from alembic import op

revision = "e3f4a5b6c904"
down_revision = "d2e3f4a5b903"
branch_labels = None
depends_on = None

_COLUMNS = [
    ("whatsapp_qr_accounts", sa.Column(
        "first_connected_at", sa.DateTime(), nullable=True)),
    ("whatsapp_qr_accounts", sa.Column(
        "circuit_state", sa.String(20), server_default="")),
    ("whatsapp_qr_accounts", sa.Column(
        "circuit_at", sa.DateTime(), nullable=True)),
    ("whatsapp_qr_outreach", sa.Column(
        "variant", sa.String(10), server_default="")),
    ("whatsapp_qr_outreach", sa.Column(
        "product_name", sa.String(255), server_default="")),
    ("whatsapp_qr_outreach", sa.Column(
        "number_check", sa.String(20), server_default="")),
    ("whatsapp_qr_outreach", sa.Column(
        "checked_at", sa.DateTime(), nullable=True)),
    ("whatsapp_qr_outreach", sa.Column(
        "scheduled_after", sa.DateTime(), nullable=True)),
    ("whatsapp_qr_outreach", sa.Column(
        "buyer_timezone", sa.String(60), server_default="")),
    ("whatsapp_qr_outreach", sa.Column(
        "intent_level", sa.String(20), server_default="")),
    ("whatsapp_qr_outreach", sa.Column(
        "intent_reason", sa.Text(), server_default="")),
    ("whatsapp_qr_outreach", sa.Column(
        "intent_at", sa.DateTime(), nullable=True)),
    ("acquisition_candidates", sa.Column(
        "whatsapp_phone", sa.String(30), server_default="")),
    ("acquisition_candidates", sa.Column(
        "whatsapp_source", sa.String(50), server_default="")),
    ("acquisition_candidates", sa.Column(
        "whatsapp_checked_at", sa.DateTime(), nullable=True)),
]


def upgrade() -> None:
    for table, column in _COLUMNS:
        op.add_column(table, column)


def downgrade() -> None:
    for table, column in reversed(_COLUMNS):
        op.drop_column(table, column.name)
