"""Employee roles, ownership, audit log （客户带不走）.

Role becomes plain varchar (admin/manager/sales/readonly); legacy
member rows become manager (no behaviour loss). Postgres enum type
userrole is converted via CAST, then dropped. owner_user_id added to
companies/people/opportunities/tasks/quote_requests (NULL = unassigned
pool). audit_logs table created.

Revision ID: e1f2a3b4c605
Revises: d8e2f3a4b105
"""

import sqlalchemy as sa
from alembic import op

revision = "e1f2a3b4c605"
down_revision = "d8e2f3a4b105"
branch_labels = None
depends_on = None

OWNER_TABLES = ["companies", "people", "opportunities", "tasks", "quote_requests"]


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            "ALTER TABLE users ALTER COLUMN role TYPE VARCHAR(20) "
            "USING LOWER(role::text)"
        )
        op.execute("DROP TYPE IF EXISTS userrole")
    op.execute("UPDATE users SET role='manager' WHERE role IN ('member','MEMBER')")
    op.execute("UPDATE users SET role=LOWER(role)")
    for table in OWNER_TABLES:
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("owner_user_id", sa.Integer(), nullable=True))
            batch.create_foreign_key(
                f"fk_{table}_owner_user", "users", ["owner_user_id"], ["id"]
            )
        op.create_index(f"ix_{table}_owner_user_id", table, ["owner_user_id"])
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id"),
                  nullable=True, index=True),
        sa.Column("actor_email", sa.String(255), server_default=""),
        sa.Column("action", sa.String(50), nullable=False, index=True),
        sa.Column("entity", sa.String(50), server_default="", index=True),
        sa.Column("entity_id", sa.Integer(), nullable=True),
        sa.Column("detail", sa.Text(), server_default=""),
        sa.Column("ip", sa.String(64), server_default=""),
        sa.Column("created_at", sa.DateTime(), index=True),
    )


def downgrade():
    op.drop_table("audit_logs")
    for table in OWNER_TABLES:
        op.drop_index(f"ix_{table}_owner_user_id", table_name=table)
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(f"fk_{table}_owner_user", type_="foreignkey")
            batch.drop_column("owner_user_id")
    op.execute(
        "UPDATE users SET role='member' "
        "WHERE role IN ('manager','sales','readonly')"
    )
