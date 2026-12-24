"""Unified external-link registration account per site.

One account set per site (CSOMALL / GNKER / WagNest), entered once
at the top of /links. Password itself is never stored; only reg
email/username and the Secure Vault reference identifier. Existing
per-platform account values are carried over (first non-empty set
per site wins); the old columns stay for compatibility.
"""

import sqlalchemy as sa
from alembic import op

revision = "f6a7b8c9d103"
down_revision = "e5f6a7b8c902"
branch_labels = None
depends_on = None

_SITE_DOMAINS = {"CSOMALL": "csomall.com", "GNKER": "gnker.com"}


def upgrade() -> None:
    op.create_table(
        "link_site_accounts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("site", sa.String(100), nullable=False),
        sa.Column("reg_email", sa.String(255), nullable=False, server_default=""),
        sa.Column("reg_username", sa.String(255), nullable=False, server_default=""),
        sa.Column("vault_ref", sa.String(255), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_link_site_accounts_site", "link_site_accounts", ["site"], unique=True
    )
    # Carry over any per-platform account already entered. The site
    # enum is stored as member name in Postgres, value in SQLite.
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT CAST(site AS VARCHAR), reg_email, reg_username, vault_ref "
            "FROM external_link_platforms "
            "WHERE reg_email <> '' OR reg_username <> '' OR vault_ref <> '' "
            "ORDER BY id"
        )
    ).fetchall()
    seen = set()
    for site, reg_email, reg_username, vault_ref in rows:
        domain = _SITE_DOMAINS.get(site, site)
        if domain in seen:
            continue
        seen.add(domain)
        bind.execute(
            sa.text(
                "INSERT INTO link_site_accounts "
                "(site, reg_email, reg_username, vault_ref) "
                "VALUES (:site, :reg_email, :reg_username, :vault_ref)"
            ),
            {
                "site": domain,
                "reg_email": reg_email or "",
                "reg_username": reg_username or "",
                "vault_ref": vault_ref or "",
            },
        )


def downgrade() -> None:
    op.drop_index("ix_link_site_accounts_site", table_name="link_site_accounts")
    op.drop_table("link_site_accounts")
