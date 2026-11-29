"""Dual-template quotation fields on quotes + quote_line_items.

Revision ID: d8f3a1c5e907
Revises: b7c3e9a1d2f4
Create Date: 2026-11-29

All new columns are nullable (or have a safe default), so the migration
is backward compatible: the user's existing quotes (incl. the test
quote qqqq) keep working and render as template A. Plain ADD/DROP
COLUMN works on both SQLite (tests) and Postgres (server) — no batch
mode, so no table rebuild and no FK/PK risk (see the phase-3 lesson in
the deploy notes).
"""

revision = "d8f3a1c5e907"
down_revision = "b7c3e9a1d2f4"
branch_labels = None
depends_on = None


from alembic import op
import sqlalchemy as sa


_QUOTE_COLUMNS = [
    ("template", sa.String(10)),
    ("lead_time", sa.String(100)),
    ("port_of_loading", sa.String(100)),
    ("destination_port", sa.String(100)),
    ("shipping_method", sa.String(100)),
    ("order_type", sa.String(100)),
    ("setup_fee", sa.Numeric(14, 2)),
    ("discount", sa.Numeric(14, 2)),
    ("freight", sa.Numeric(14, 2)),
    ("remarks", sa.Text()),
    ("terms_override", sa.Text()),
    ("show_images", sa.Boolean()),
    ("total_cartons", sa.Integer()),
    ("total_gw_kg", sa.Numeric(14, 2)),
    ("total_volume_cbm", sa.Numeric(14, 3)),
]

_LINE_COLUMNS = [
    ("unit", sa.String(20)),
    ("hs_code", sa.String(30)),
    ("packing", sa.String(500)),
    ("image", sa.String(500)),
    ("customization", sa.Text()),
]


def upgrade() -> None:
    for name, coltype in _QUOTE_COLUMNS:
        op.add_column("quotes", sa.Column(name, coltype, nullable=True))
    for name, coltype in _LINE_COLUMNS:
        op.add_column("quote_line_items", sa.Column(name, coltype, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(_LINE_COLUMNS):
        op.drop_column("quote_line_items", name)
    for name, _ in reversed(_QUOTE_COLUMNS):
        op.drop_column("quotes", name)
