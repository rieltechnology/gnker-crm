"""Owner columns on quotes/samples/PI/contracts (commercial audit P0).

Backfill from the linked opportunity's owner so existing records keep
their visibility; records without an opportunity stay in the pool.

Revision ID: b2c3d4e5f601
Revises: a1b2c3d4e501
"""

import sqlalchemy as sa
from alembic import op

revision = "b2c3d4e5f601"
down_revision = "a1b2c3d4e501"
branch_labels = None
depends_on = None

TABLES = ["quotes", "samples", "proforma_invoices", "sales_contracts"]


def upgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.add_column(
                sa.Column("owner_user_id", sa.Integer(), nullable=True)
            )
            batch.create_foreign_key(
                f"fk_{table}_owner_user", "users", ["owner_user_id"], ["id"]
            )
        op.create_index(f"ix_{table}_owner_user_id", table, ["owner_user_id"])
        op.execute(
            f"UPDATE {table} SET owner_user_id = ("
            f"SELECT owner_user_id FROM opportunities "
            f"WHERE opportunities.id = {table}.opportunity_id) "
            f"WHERE opportunity_id IS NOT NULL"
        )


def downgrade() -> None:
    for table in TABLES:
        op.drop_index(f"ix_{table}_owner_user_id", table_name=table)
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(f"fk_{table}_owner_user", type_="foreignkey")
            batch.drop_column("owner_user_id")
