"""Document library: user-created folders + folder_id on documents.

Revision ID: 7a56330ea40d
Revises: 717014edd7a1
Create Date: 2026-11-29

- New table `document_folders` (id / name / parent_id / created_at):
  folders are database rows only, never filesystem paths, so a folder
  name can be anything the user types without any traversal risk.
- New nullable `documents.folder_id` (indexed). The column is added
  WITHOUT a database-level foreign key: SQLite cannot ALTER a table
  to add a foreign-key constraint (NotImplementedError), and the same
  plain-ADD-COLUMN pattern is what the earlier library migration used.
  Referential integrity is enforced by the service layer instead
  (move/create validate the folder exists; delete refuses a folder
  that still holds files). The ORM model still declares the FK for the
  relationship join, so a fresh create_all schema has it.
- Data migration (`assign_note_folders`): one root folder per distinct
  non-empty `note` value already in `documents` (the 12 product
  groups: K500, RF039, K400, K801, Core 24, Core Business, Core Home,
  Core 30, Go, Prime Pro, Prime Slim, Prime Studio), then every
  document is assigned to the folder matching its own note. Files
  with an empty note stay at the root. The statements are idempotent
  (INSERT ... WHERE NOT EXISTS; UPDATE only touches folder_id IS NULL
  rows), so re-running them — after a partial failure, or on a second
  upgrade — creates nothing twice.

Plain DDL + plain SQL: no batch mode needed on either SQLite (tests)
or Postgres (server).
"""

revision = "7a56330ea40d"
down_revision = "717014edd7a1"
branch_labels = None
depends_on = None


from datetime import datetime

from alembic import op
import sqlalchemy as sa


def assign_note_folders(bind) -> None:
    """Create one root folder per distinct note and assign documents.

    `bind` is a SQLAlchemy connection (op.get_bind() in upgrade, or a
    plain engine connection in tests). Safe to call repeatedly.
    """
    notes = [
        row[0]
        for row in bind.execute(
            sa.text(
                "SELECT DISTINCT note FROM documents "
                "WHERE note IS NOT NULL AND note != ''"
            )
        ).fetchall()
    ]
    for note in notes:
        bind.execute(
            sa.text(
                "INSERT INTO document_folders (name, parent_id, created_at) "
                # CAST the SELECT-list parameter to VARCHAR: the same
                # :name is also used in the WHERE clause against the
                # varchar `name` column, and PostgreSQL/psycopg refuse
                # the untyped SELECT-list use as ambiguous
                # ("text versus character varying"). SQLite accepts
                # the uncast form, which is why tests passed.
                "SELECT CAST(:name AS VARCHAR), NULL, :now WHERE NOT EXISTS ("
                "SELECT 1 FROM document_folders "
                "WHERE name = :name AND parent_id IS NULL)"
            ),
            {"name": note, "now": datetime.utcnow()},
        )
        bind.execute(
            sa.text(
                "UPDATE documents SET folder_id = ("
                "SELECT id FROM document_folders "
                "WHERE name = :name AND parent_id IS NULL) "
                "WHERE note = :name AND folder_id IS NULL"
            ),
            {"name": note},
        )


def upgrade() -> None:
    op.create_table(
        "document_folders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column(
            "parent_id",
            sa.Integer(),
            sa.ForeignKey("document_folders.id"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "documents",
        # No ForeignKey here: SQLite refuses ALTER TABLE ... ADD
        # CONSTRAINT (see module docstring). Plain integer + index.
        sa.Column("folder_id", sa.Integer(), nullable=True),
    )
    op.create_index("ix_documents_folder_id", "documents", ["folder_id"])
    assign_note_folders(op.get_bind())


def downgrade() -> None:
    op.drop_index("ix_documents_folder_id", table_name="documents")
    op.drop_column("documents", "folder_id")
    op.drop_table("document_folders")
