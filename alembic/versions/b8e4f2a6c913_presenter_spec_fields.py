"""Presenter spec fields on products.

Revision ID: b8e4f2a6c913
Revises: d2f7a91c4b03
Create Date: 2026-12-11

The 12 structured spec fields from Phase 1 are AIO-oriented; presenter
（翻页笔） products had nowhere to put their core specs. Adds 7 optional
presenter fields (wireless/laser range, controls, power/battery,
connectivity, warranty, certifications), all defaulting to "" （待定）.
Plain varchar/text columns, no enum types.
"""

revision = "b8e4f2a6c913"
down_revision = "d2f7a91c4b03"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op

_COLUMNS = (
    ("wireless_range", sa.String(100)),
    ("laser_range", sa.String(100)),
    ("controls", sa.Text()),
    ("power_battery", sa.String(255)),
    ("connectivity", sa.String(255)),
    ("warranty", sa.String(100)),
    ("certifications", sa.Text()),
)


def upgrade() -> None:
    for name, type_ in _COLUMNS:
        op.add_column(
            "products",
            sa.Column(name, type_, nullable=False, server_default=""),
        )


def downgrade() -> None:
    for name, _type in reversed(_COLUMNS):
        op.drop_column("products", name)
