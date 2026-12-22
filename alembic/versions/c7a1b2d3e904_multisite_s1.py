"""S1 multi-site foundation: sites, user_sites, site_id everywhere.

Revision ID: c7a1b2d3e904
Revises: b4c9d1e2f807
"""

import sqlalchemy as sa
from alembic import op

revision = "c7a1b2d3e904"
down_revision = "b4c9d1e2f807"
branch_labels = None
depends_on = None

SCOPED_TABLES = [
    "companies", "people", "opportunities", "quotes", "proforma_invoices",
    "sales_contracts", "samples", "products", "product_assets", "messages",
    "mail_accounts", "whatsapp_accounts", "whatsapp_conversations",
    "whatsapp_broadcasts", "messenger_accounts", "messenger_conversations",
    "web_chat_conversations", "quote_requests", "price_tiers",
    "acquisition_candidates", "acquisition_leads", "outreach_templates",
    "outreach_sequences", "outreach_sends", "tasks", "notes", "documents",
    "external_link_platforms", "workflows", "customer_tags", "api_tokens",
]


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())

    if "sites" not in existing:
        op.create_table(
            "sites",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("brand_name", sa.String(120), server_default=""),
            sa.Column("domain", sa.String(255), server_default=""),
            sa.Column("logo_url", sa.String(500), server_default=""),
            sa.Column("primary_color", sa.String(20), server_default=""),
            sa.Column("currency", sa.String(10), server_default="USD"),
            sa.Column("default_language", sa.String(10), server_default="en"),
            sa.Column("business_type", sa.String(20), server_default="B2B"),
            sa.Column("status", sa.String(20), server_default="active"),
            sa.Column("created_at", sa.DateTime(), nullable=True),
        )
    if "user_sites" not in existing:
        op.create_table(
            "user_sites",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(),
                      sa.ForeignKey("users.id", ondelete="CASCADE")),
            sa.Column("site_id", sa.Integer(),
                      sa.ForeignKey("sites.id", ondelete="CASCADE")),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("user_id", "site_id"),
        )
        op.create_index("ix_user_sites_user_id", "user_sites", ["user_id"])
        op.create_index("ix_user_sites_site_id", "user_sites", ["site_id"])

    # Seed GNKER as site 1.
    bind.execute(sa.text(
        "INSERT INTO sites (id, name, brand_name, domain, business_type, "
        "status, currency, default_language) VALUES (1, 'GNKER', 'GNKER', "
        "'www.gnker.com', 'B2B', 'active', 'USD', 'en') "
        "ON CONFLICT (id) DO NOTHING"
        if bind.dialect.name == "postgresql" else
        "INSERT OR IGNORE INTO sites (id, name, brand_name, domain, "
        "business_type, status, currency, default_language) VALUES "
        "(1, 'GNKER', 'GNKER', 'www.gnker.com', 'B2B', 'active', 'USD', 'en')"
    ))

    for table in SCOPED_TABLES:
        if table not in existing:
            continue
        cols = {c["name"] for c in inspector.get_columns(table)}
        if "site_id" not in cols:
            col = sa.Column("site_id", sa.Integer(),
                            sa.ForeignKey("sites.id", name=f"fk_{table}_site_id"), server_default="1")
            if bind.dialect.name == "sqlite":
                with op.batch_alter_table(table) as batch:
                    batch.add_column(col)
            else:
                op.add_column(table, col)
            op.create_index(f"ix_{table}_site_id", table, ["site_id"])
        bind.execute(sa.text(
            f"UPDATE {table} SET site_id = 1 WHERE site_id IS NULL"
        ))

    # Existing users keep access to GNKER.
    if "users" in existing:
        bind.execute(sa.text(
            "INSERT INTO user_sites (user_id, site_id) "
            "SELECT id, 1 FROM users WHERE id NOT IN "
            "(SELECT user_id FROM user_sites WHERE site_id = 1)"
        ))


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    for table in SCOPED_TABLES:
        if table not in existing:
            continue
        cols = {c["name"] for c in inspector.get_columns(table)}
        if "site_id" in cols:
            idx = {i["name"] for i in inspector.get_indexes(table)}
            if f"ix_{table}_site_id" in idx:
                op.drop_index(f"ix_{table}_site_id", table_name=table)
            with op.batch_alter_table(table) as batch:
                batch.drop_column("site_id")
    if "user_sites" in existing:
        op.drop_table("user_sites")
    if "sites" in existing:
        op.drop_table("sites")
