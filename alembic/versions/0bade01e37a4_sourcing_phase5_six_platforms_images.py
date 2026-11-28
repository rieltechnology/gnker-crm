"""sourcing phase 5 — six more platforms + rehosted images

Revision ID: 0bade01e37a4
Revises: ed9c737aa1eb
Create Date: 2026-11-28

- sourcing_items.stock_qty (nullable int) + tags (Text, server default "")
  for the Etsy export columns.
- New table sourcing_images: one row per (item, source_url) — the worker
  downloads the remote image into UPLOADS_DIR and the row records the
  local relative path, status, dimensions and bytes. A JPG derivative
  path lives on the same row (not a second row) so the (item, source_url)
  uniqueness key stays intact.
- Fee-rate seed: the 20 rows for the six new platforms (Etsy,
  MercadoLibre, Coupang, Fruugo, Allegro, eMAG) from
  app/data/fee_rates_seed.json, inserted idempotently (NOT EXISTS on
  platform + category + fulfillment_mode), so a re-run never duplicates
  them. Range-only commissions stay NULL — the calculator warns instead
  of inventing a midpoint.

All NOT NULL columns on the new table either carry a server default or
are supplied at insert time; the table starts empty, and the two new
item columns are nullable / server-defaulted, so the migration is safe
on a DB that already has rows.
"""

revision = "0bade01e37a4"
down_revision = "ed9c737aa1eb"
branch_labels = None
depends_on = None


import json
from datetime import date, datetime
from pathlib import Path

from alembic import op
import sqlalchemy as sa

NEW_PLATFORMS = {"Etsy", "MercadoLibre", "Coupang", "Fruugo", "Allegro", "eMAG"}

_SEED_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "app" / "data" / "fee_rates_seed.json"
)

_FEE_COLUMNS = [
    "platform", "category", "fulfillment_mode", "commission_pct",
    "commission_min", "transaction_fee_pct", "fixed_fee",
    "fulfillment_fee", "currency", "tiers_json", "version",
    "effective_date", "source", "notes", "is_active",
    "created_at", "updated_at",
]


def _new_platform_seed_rows() -> list:
    if not _SEED_PATH.exists():
        return []
    rows = json.loads(_SEED_PATH.read_text(encoding="utf-8"))
    return [r for r in rows if r.get("platform") in NEW_PLATFORMS]


def _seed_fee_rates() -> None:
    conn = op.get_bind()
    now = datetime.utcnow()
    fee_rates = sa.table(
        "fee_rates",
        *[sa.column(name) for name in _FEE_COLUMNS],
    )
    for row in _new_platform_seed_rows():
        exists = conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM fee_rates "
                "WHERE platform = :p AND category = :c AND fulfillment_mode = :f"
            ),
            {
                "p": row.get("platform", ""),
                "c": row.get("category", ""),
                "f": row.get("fulfillment_mode", ""),
            },
        ).scalar()
        if exists:
            continue
        effective = row.get("effective_date")
        if isinstance(effective, str) and effective:
            effective = date.fromisoformat(effective)
        else:
            effective = None
        op.bulk_insert(
            fee_rates,
            [
                {
                    "platform": row.get("platform", ""),
                    "category": row.get("category", ""),
                    "fulfillment_mode": row.get("fulfillment_mode", ""),
                    "commission_pct": row.get("commission_pct"),
                    "commission_min": row.get("commission_min"),
                    "transaction_fee_pct": row.get("transaction_fee_pct"),
                    "fixed_fee": row.get("fixed_fee"),
                    "fulfillment_fee": row.get("fulfillment_fee"),
                    "currency": row.get("currency", "USD"),
                    "tiers_json": row.get("tiers_json", "[]"),
                    "version": row.get("version", "2026-11-28"),
                    "effective_date": effective,
                    "source": row.get("source", ""),
                    "notes": row.get("notes", ""),
                    "is_active": True,
                    "created_at": now,
                    "updated_at": now,
                }
            ],
        )


def upgrade() -> None:
    op.add_column(
        "sourcing_items", sa.Column("stock_qty", sa.Integer(), nullable=True)
    )
    op.add_column(
        "sourcing_items",
        sa.Column("tags", sa.Text(), nullable=False, server_default=""),
    )
    op.create_table(
        "sourcing_images",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("sourcing_item_id", sa.Integer(), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("local_path", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("derivative_path", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
        sa.Column("content_type", sa.String(length=100), nullable=False, server_default=""),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("downloaded_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["sourcing_item_id"], ["sourcing_items.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "sourcing_item_id", "source_url", name="uq_image_item_url"
        ),
    )
    _seed_fee_rates()


def downgrade() -> None:
    conn = op.get_bind()
    for row in _new_platform_seed_rows():
        conn.execute(
            sa.text(
                "DELETE FROM fee_rates "
                "WHERE platform = :p AND category = :c AND fulfillment_mode = :f"
            ),
            {
                "p": row.get("platform", ""),
                "c": row.get("category", ""),
                "f": row.get("fulfillment_mode", ""),
            },
        )
    op.drop_table("sourcing_images")
    op.drop_column("sourcing_items", "tags")
    op.drop_column("sourcing_items", "stock_qty")
