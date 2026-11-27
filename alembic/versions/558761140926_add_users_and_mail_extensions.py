"""add users and mail extensions

Revision ID: 558761140926
Revises: 5a008570f777
Create Date: 2026-11-27 16:15:45.961463

Phase 3: login users + mail account credential storage + message threading
and soft-delete columns.

Every NOT NULL column added to a non-empty table carries a server_default
(the lesson from the previous batch: an ALTER ADD COLUMN without a default
fails on a table that already has rows).

Batch mode is used ONLY on SQLite (which cannot ALTER a table to add a
UNIQUE constraint or a foreign key). On Postgres, plain ALTERs are used:
batch mode with recreate="always" tried to rebuild mail_accounts and drop
its primary key, which the messages.account_id foreign key depends on —
that failed the first deploy of this revision (2026-11-28, rolled back
cleanly, DB stayed at 5a008570f777).
"""

revision = "558761140926"
down_revision = "5a008570f777"
branch_labels = None
depends_on = None


from contextlib import contextmanager

from alembic import context, op
import sqlalchemy as sa


@contextmanager
def _alter(table):
    """Batch alter on SQLite, plain ops everywhere else.

    batch_op methods are bound to the table; the plain op.* functions take
    the table name first, so _PlainAlter adapts the two call shapes.
    """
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

    def create_unique_constraint(self, name, columns):
        op.create_unique_constraint(name, self.table, columns)

    def create_foreign_key(self, name, referent, local_cols, remote_cols):
        op.create_foreign_key(name, self.table, referent, local_cols, remote_cols)

    def drop_constraint(self, name, type_=None):
        op.drop_constraint(name, self.table, type_=type_)


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=False),
        sa.Column("role", sa.Enum("ADMIN", "MEMBER", name="userrole"), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
    )
    with _alter("mail_accounts") as alter:
        alter.add_column(
            sa.Column("credentials_encrypted", sa.Text(), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("gmail_history_id", sa.String(length=255), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("sync_state", sa.Text(), nullable=False, server_default="{}")
        )
        alter.add_column(sa.Column("last_sync_at", sa.DateTime(), nullable=True))
        alter.add_column(
            sa.Column("last_sync_error", sa.Text(), nullable=False, server_default="")
        )
    with _alter("messages") as alter:
        alter.add_column(sa.Column("provider_id", sa.String(length=255), nullable=True))
        alter.add_column(
            sa.Column("cc", sa.String(length=1000), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("body_html", sa.Text(), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        alter.add_column(
            sa.Column("message_id_header", sa.String(length=255), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("in_reply_to", sa.String(length=255), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("references_header", sa.Text(), nullable=False, server_default="")
        )
        alter.add_column(
            sa.Column("attachments_json", sa.Text(), nullable=False, server_default="[]")
        )
        alter.add_column(sa.Column("company_id", sa.Integer(), nullable=True))
        alter.add_column(sa.Column("person_id", sa.Integer(), nullable=True))
        alter.create_unique_constraint(
            "uq_message_account_provider", ["account_id", "provider_id"]
        )
        alter.create_foreign_key(
            "fk_messages_company_id", "companies", ["company_id"], ["id"]
        )
        alter.create_foreign_key(
            "fk_messages_person_id", "people", ["person_id"], ["id"]
        )


def downgrade() -> None:
    with _alter("messages") as alter:
        alter.drop_constraint("fk_messages_person_id", type_="foreignkey")
        alter.drop_constraint("fk_messages_company_id", type_="foreignkey")
        alter.drop_constraint("uq_message_account_provider", type_="unique")
        alter.drop_column("person_id")
        alter.drop_column("company_id")
        alter.drop_column("attachments_json")
        alter.drop_column("references_header")
        alter.drop_column("in_reply_to")
        alter.drop_column("message_id_header")
        alter.drop_column("is_deleted")
        alter.drop_column("body_html")
        alter.drop_column("cc")
        alter.drop_column("provider_id")
    with _alter("mail_accounts") as alter:
        alter.drop_column("last_sync_error")
        alter.drop_column("last_sync_at")
        alter.drop_column("sync_state")
        alter.drop_column("gmail_history_id")
        alter.drop_column("credentials_encrypted")
    op.drop_table("users")
