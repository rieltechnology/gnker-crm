"""Product master data + product assets （产品资料与认证库 Phase 1).

Revision ID: c4a91f2e8b73
Revises: 7f85bab6e70c
Create Date: 2026-12-11

Adds the WordPress page binding + structured spec columns to
``products`` and the ``product_assets`` table (datasheets /
certificates with version + expiry management).

The four page IDs the user named on 2026-12-11 are backfilled where a
product matches by SKU/name and has no binding yet (K400 post=77,
Prime Slim post=232, Core Home post=423, Core Business post=422).
Other models get their slug from the hourly listing sync (card link)
and stay editable in the UI — nothing else is guessed here.
"""

revision = "c4a91f2e8b73"
down_revision = "7f85bab6e70c"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op

_PRODUCT_COLUMNS = (
    ("wp_page_id", sa.Integer()),
    ("wp_slug", sa.String(255)),
    ("screen_size", sa.String(100)),
    ("resolution", sa.String(100)),
    ("cpu_options", sa.Text()),
    ("memory_options", sa.Text()),
    ("storage_options", sa.Text()),
    ("os_options", sa.Text()),
    ("io_ports", sa.Text()),
    ("moq", sa.Integer()),
    ("sample_lead_time", sa.String(100)),
    ("production_lead_time", sa.String(100)),
    ("carton_size", sa.String(255)),
    ("gross_weight", sa.String(100)),
)

_ASSET_TYPE = sa.Enum(
    "DATASHEET", "CERTIFICATE", "OTHER",
    name="productassettype", create_type=False,
)
_CERT_TYPE = sa.Enum(
    "ISO", "CE", "FCC", "ROHS", "UN38_3", "OTHER",
    name="certificatetype", create_type=False,
)


def upgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"
    if is_postgres:
        # Postgres needs the enum types to exist before the table can
        # use them; Alembic/SQLAlchemy create_type=False above means
        # create_table will not do it implicitly. SQLite has no native
        # enums, so create them only on Postgres (same proven pattern
        # as 7f85bab6e70c).
        sa.Enum(
            "DATASHEET", "CERTIFICATE", "OTHER", name="productassettype"
        ).create(bind)
        sa.Enum(
            "ISO", "CE", "FCC", "ROHS", "UN38_3", "OTHER",
            name="certificatetype",
        ).create(bind)

    for name, type_ in _PRODUCT_COLUMNS:
        if name in ("wp_page_id", "moq"):
            op.add_column("products", sa.Column(name, type_, nullable=True))
        else:
            op.add_column(
                "products",
                sa.Column(name, type_, nullable=False, server_default=""),
            )
    op.create_index("ix_products_wp_page_id", "products", ["wp_page_id"])
    op.create_index("ix_products_wp_slug", "products", ["wp_slug"])

    op.create_table(
        "product_assets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "product_id", sa.Integer(),
            sa.ForeignKey("products.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("asset_type", _ASSET_TYPE, nullable=False),
        sa.Column("cert_type", _CERT_TYPE, nullable=True),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("stored_path", sa.String(500), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column(
            "file_size", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column(
            "mime", sa.String(255), nullable=False,
            server_default="application/octet-stream",
        ),
        sa.Column(
            "version", sa.String(100), nullable=False, server_default=""
        ),
        sa.Column("issued_date", sa.Date(), nullable=True),
        sa.Column("expiry_date", sa.Date(), nullable=True),
        sa.Column(
            "is_current", sa.Boolean(), nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "supersedes_id", sa.Integer(),
            sa.ForeignKey("product_assets.id"), nullable=True,
        ),
        sa.Column("notes", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "uploaded_by", sa.Integer(),
            sa.ForeignKey("users.id"), nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_product_assets_product_type_current",
        "product_assets",
        ["product_id", "asset_type", "is_current"],
    )
    op.create_index(
        "ix_product_assets_expiry_date", "product_assets", ["expiry_date"]
    )

    # Known page bindings (user, 2026-12-11). Only fill blanks; a
    # binding someone already typed in is never overwritten. Slugs are
    # set only where the listing card link proves them (k400 /
    # prime-slim); Core Home / Core Business slugs arrive via sync.
    op.execute(sa.text(
        "UPDATE products SET wp_page_id = 77, "
        "wp_slug = CASE WHEN wp_slug = '' THEN 'k400' ELSE wp_slug END "
        "WHERE upper(sku) = 'K400' AND wp_page_id IS NULL"
    ))
    op.execute(sa.text(
        "UPDATE products SET wp_page_id = 232, "
        "wp_slug = CASE WHEN wp_slug = '' THEN 'prime-slim' ELSE wp_slug END "
        "WHERE wp_page_id IS NULL AND (upper(sku) LIKE 'PRIME-SLIM%' "
        "OR lower(name) LIKE 'prime slim%')"
    ))
    op.execute(sa.text(
        "UPDATE products SET wp_page_id = 423 "
        "WHERE wp_page_id IS NULL AND (upper(sku) LIKE 'CORE-HOME%' "
        "OR lower(name) LIKE 'core home%')"
    ))
    op.execute(sa.text(
        "UPDATE products SET wp_page_id = 422 "
        "WHERE wp_page_id IS NULL AND (upper(sku) LIKE 'CORE-BUSINESS%' "
        "OR lower(name) LIKE 'core business%')"
    ))


def downgrade() -> None:
    op.drop_index("ix_product_assets_expiry_date", table_name="product_assets")
    op.drop_index(
        "ix_product_assets_product_type_current", table_name="product_assets"
    )
    op.drop_table("product_assets")
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        sa.Enum(
            "ISO", "CE", "FCC", "ROHS", "UN38_3", "OTHER",
            name="certificatetype",
        ).drop(bind)
        sa.Enum(
            "DATASHEET", "CERTIFICATE", "OTHER", name="productassettype"
        ).drop(bind)
    op.drop_index("ix_products_wp_slug", table_name="products")
    op.drop_index("ix_products_wp_page_id", table_name="products")
    for name, _type in reversed(_PRODUCT_COLUMNS):
        op.drop_column("products", name)
