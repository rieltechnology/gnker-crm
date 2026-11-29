"""Document library: legacy_id / sha256 / width / height on documents.

Revision ID: 717014edd7a1
Revises: 109efcf2818e
Create Date: 2026-11-29

Adds the four columns the docs-library migration needs (see
docs-migration-plan.md §4.2):
- legacy_id: old crm-hooks millisecond-timestamp id, unique — the
  /mail/api/docs/file/<legacy_id> compat redirect looks rows up by it.
- sha256: file content hash, unique — dedup guard (the old library
  had one byte-identical duplicate pair).
- width / height: image pixel size, shown on the list page.

Plain ADD COLUMN + CREATE UNIQUE INDEX: nullable columns and indexes
work the same on SQLite (tests) and Postgres (server), so no batch
mode is needed. Unique indexes accept multiple NULLs on both engines,
so pre-existing rows (all NULL here) are unaffected.
"""

revision = "717014edd7a1"
down_revision = "109efcf2818e"
branch_labels = None
depends_on = None


from alembic import op
import sqlalchemy as sa


def upgrade() -> None:
    op.add_column("documents", sa.Column("legacy_id", sa.String(32), nullable=True))
    op.add_column("documents", sa.Column("sha256", sa.String(64), nullable=True))
    op.add_column("documents", sa.Column("width", sa.Integer(), nullable=True))
    op.add_column("documents", sa.Column("height", sa.Integer(), nullable=True))
    op.create_index(
        "ix_documents_legacy_id", "documents", ["legacy_id"], unique=True
    )
    op.create_index("ix_documents_sha256", "documents", ["sha256"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_documents_sha256", table_name="documents")
    op.drop_index("ix_documents_legacy_id", table_name="documents")
    op.drop_column("documents", "height")
    op.drop_column("documents", "width")
    op.drop_column("documents", "sha256")
    op.drop_column("documents", "legacy_id")
