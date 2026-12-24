"""External link registration account + vault reference.

Password itself is never stored; only reg email/username and the
Secure Vault reference identifier.
"""

import sqlalchemy as sa
from alembic import op

revision = "e5f6a7b8c902"
down_revision = "d4e5f6a7b801"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "external_link_platforms",
        sa.Column("reg_email", sa.String(255), nullable=False, server_default=""),
    )
    op.add_column(
        "external_link_platforms",
        sa.Column("reg_username", sa.String(255), nullable=False, server_default=""),
    )
    op.add_column(
        "external_link_platforms",
        sa.Column("vault_ref", sa.String(255), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("external_link_platforms", "vault_ref")
    op.drop_column("external_link_platforms", "reg_username")
    op.drop_column("external_link_platforms", "reg_email")
