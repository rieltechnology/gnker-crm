"""phase 4 platform export + pricing + collector tokens

Revision ID: 30bf793998db
Revises: 558761140926
Create Date: 2026-11-28

New tables: api_tokens, fee_rates, sourcing_platform_prices, export_logs.
New columns on sourcing_items (all NOT NULL ones carry server_default —
the lesson from the previous batches: an ALTER ADD COLUMN without a
default fails on a table that already has rows).

Batch mode is used ONLY on SQLite. On Postgres, plain ALTERs are used
(batch mode with recreate="always" broke the mail_accounts PK in the
phase 3 deploy — see 558761140926).

Fee rates are seeded from app/data/fee_rates_seed.json (2026 public
rates, version + effective date + source). The seed runs only when the
fee_rates table is empty, so a re-run never duplicates rows.
"""

revision = "30bf793998db"
down_revision = "558761140926"
branch_labels = None
depends_on = None


import json
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from alembic import context, op
import sqlalchemy as sa


@contextmanager
def _alter(table):
    """Batch alter on SQLite, plain ops everywhere else."""
    if context.get_context().dialect.name == "sqlite":
        with op.batch_alter_table(table, recreate="always") as batch_op:
            yield batch_op
    else:
        yield _PlainAlter(table)


class _PlainAlter:
    def __init__(self, table):
        self.table = table

    def add_column(self, column):
        op.add_column(self.table, column)

    def drop_column(self, name):
        op.drop_column(self.table, name)


def _seed_fee_rates() -> None:
    seed_path = (
        Path(__file__).resolve().parents[2]
        / "app"
        / "data"
        / "fee_rates_seed.json"
    )
    rows = json.loads(seed_path.read_text(encoding="utf-8"))
    conn = op.get_bind()
    count = conn.execute(sa.text("SELECT COUNT(*) FROM fee_rates")).scalar()
    if count:
        return
    fee_rates = sa.table(
        "fee_rates",
        sa.column("platform", sa.String),
        sa.column("category", sa.String),
        sa.column("fulfillment_mode", sa.String),
        sa.column("commission_pct", sa.Numeric),
        sa.column("commission_min", sa.Numeric),
        sa.column("transaction_fee_pct", sa.Numeric),
        sa.column("fixed_fee", sa.Numeric),
        sa.column("fulfillment_fee", sa.Numeric),
        sa.column("currency", sa.String),
        sa.column("tiers_json", sa.Text),
        sa.column("version", sa.String),
        sa.column("effective_date", sa.Date),
        sa.column("source", sa.Text),
        sa.column("notes", sa.Text),
        sa.column("is_active", sa.Boolean),
        # created_at/updated_at are NOT NULL with no server default, so
        # the bulk insert must supply them (raw SQL bypasses the ORM's
        # Python-side defaults — this was the bug that broke the first
        # upgrade attempt on a non-empty DB).
        sa.column("created_at", sa.DateTime),
        sa.column("updated_at", sa.DateTime),
    )
    values = []
    now = datetime.utcnow()
    for r in rows:
        effective = r.get("effective_date")
        values.append(
            {
                "platform": r["platform"],
                "category": r.get("category", ""),
                "fulfillment_mode": r.get("fulfillment_mode", ""),
                "commission_pct": r.get("commission_pct"),
                "commission_min": r.get("commission_min"),
                "transaction_fee_pct": r.get("transaction_fee_pct"),
                "fixed_fee": r.get("fixed_fee"),
                "fulfillment_fee": r.get("fulfillment_fee"),
                "currency": r.get("currency", "USD"),
                "tiers_json": r.get("tiers_json", "[]"),
                "version": r.get("version", "2026-11-28"),
                "effective_date": date.fromisoformat(effective) if effective else None,
                "source": r.get("source", ""),
                "notes": r.get("notes", ""),
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            }
        )
    op.bulk_insert(fee_rates, values)


def upgrade() -> None:
    op.create_table(
        "api_tokens",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("prefix", sa.String(length=16), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_table(
        "fee_rates",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("platform", sa.String(length=50), nullable=False),
        sa.Column("category", sa.String(length=200), nullable=False),
        sa.Column("fulfillment_mode", sa.String(length=50), nullable=False),
        sa.Column("commission_pct", sa.Numeric(6, 3), nullable=True),
        sa.Column("commission_min", sa.Numeric(14, 2), nullable=True),
        sa.Column("transaction_fee_pct", sa.Numeric(6, 3), nullable=True),
        sa.Column("fixed_fee", sa.Numeric(14, 2), nullable=True),
        sa.Column("fulfillment_fee", sa.Numeric(14, 2), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("tiers_json", sa.Text(), nullable=False),
        sa.Column("version", sa.String(length=50), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "sourcing_platform_prices",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("sourcing_item_id", sa.Integer(), nullable=False),
        sa.Column("platform", sa.String(length=50), nullable=False),
        sa.Column("price", sa.Numeric(14, 2), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("shipping_estimate", sa.Numeric(14, 2), nullable=True),
        sa.Column("fulfillment_mode", sa.String(length=50), nullable=False),
        sa.Column("target_margin_pct", sa.Numeric(6, 2), nullable=True),
        sa.Column("fx_rate", sa.Numeric(14, 6), nullable=True),
        sa.Column("old_price", sa.Numeric(14, 2), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["sourcing_item_id"], ["sourcing_items.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "sourcing_item_id", "platform", name="uq_item_platform_price"
        ),
    )
    op.create_table(
        "export_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("sourcing_item_id", sa.Integer(), nullable=True),
        sa.Column("sku", sa.String(length=100), nullable=False),
        sa.Column("source_platform", sa.String(length=50), nullable=False),
        sa.Column("target_platform", sa.String(length=50), nullable=False),
        sa.Column("file_format", sa.String(length=20), nullable=False),
        sa.Column("created_by_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["sourcing_item_id"], ["sourcing_items.id"]),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    with _alter("sourcing_items") as alter:
        alter.add_column(
            sa.Column("description", sa.Text(), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("brand", sa.String(length=200), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("category", sa.String(length=200), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("gtin", sa.String(length=50), nullable=False, server_default="")
        )
        alter.add_column(sa.Column("weight_kg", sa.Numeric(10, 3), nullable=True))
        alter.add_column(sa.Column("length_cm", sa.Numeric(10, 2), nullable=True))
        alter.add_column(sa.Column("width_cm", sa.Numeric(10, 2), nullable=True))
        alter.add_column(sa.Column("height_cm", sa.Numeric(10, 2), nullable=True))
        alter.add_column(
            sa.Column(
                "country_of_origin", sa.String(length=100), nullable=False,
                server_default="",
            )
        )
        alter.add_column(
            sa.Column("name_ru", sa.String(length=500), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("bullets_json", sa.Text(), nullable=False, server_default="[]")
        )
        alter.add_column(
            sa.Column("highlights", sa.Text(), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("box_contents", sa.Text(), nullable=False, server_default="")
        )
    _seed_fee_rates()


def downgrade() -> None:
    with _alter("sourcing_items") as alter:
        alter.drop_column("box_contents")
        alter.drop_column("highlights")
        alter.drop_column("bullets_json")
        alter.drop_column("name_ru")
        alter.drop_column("country_of_origin")
        alter.drop_column("height_cm")
        alter.drop_column("width_cm")
        alter.drop_column("length_cm")
        alter.drop_column("weight_kg")
        alter.drop_column("gtin")
        alter.drop_column("category")
        alter.drop_column("brand")
        alter.drop_column("description")
    op.drop_table("export_logs")
    op.drop_table("sourcing_platform_prices")
    op.drop_table("fee_rates")
    op.drop_table("api_tokens")
