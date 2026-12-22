"""Exact-model registry for auto-quote price matching.

AIO series share one website page slug (Prime Slim 24/27 both
prime-slim); price tiers must key on the exact model slug only.
Seeds the 19 current exact models. Plain columns, no enums.

Revision ID: d8e2f3a4b105
Revises: c7a1b2d3e904
"""

import sqlalchemy as sa
from alembic import op

revision = "d8e2f3a4b105"
down_revision = "c7a1b2d3e904"
branch_labels = None
depends_on = None

MODELS = [
    ("k400", "K400", "k400", "Presentation Remotes"),
    ("k500", "K500", "k500", "Presentation Remotes"),
    ("k801", "K801", "k801", "Presentation Remotes"),
    ("rf039", "RF039", "rf039", "Presentation Remotes"),
    ("prime-slim-24", "Prime Slim 24", "prime-slim", "Prime Slim"),
    ("prime-slim-27", "Prime Slim 27", "prime-slim", "Prime Slim"),
    ("prime-studio-24", "Prime Studio 24", "prime-studio", "Prime Studio"),
    ("prime-studio-27", "Prime Studio 27", "prime-studio", "Prime Studio"),
    ("prime-pro-24", "Prime Pro 24", "prime-pro", "Prime Pro"),
    ("prime-pro-27", "Prime Pro 27", "prime-pro", "Prime Pro"),
    ("core-24", "Core 24", "core", "Core"),
    ("core-27", "Core 27", "core", "Core"),
    ("core-30", "Core 30", "core", "Core"),
    ("core-home-22", "Core Home 22", "core-home", "Core Home"),
    ("core-home-24", "Core Home 24", "core-home", "Core Home"),
    ("core-business-22", "Core Business 22", "core-business", "Core Business"),
    ("core-business-24", "Core Business 24", "core-business", "Core Business"),
    ("go-22", "Go 22", "go", "Go"),
    ("go-24", "Go 24", "go", "Go"),
]


def upgrade() -> None:
    op.create_table(
        "exact_models",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "site_id", sa.Integer(),
            sa.ForeignKey("sites.id"), nullable=False, server_default="1",
        ),
        sa.Column("exact_slug", sa.String(255), nullable=False),
        sa.Column("display_name", sa.String(255), server_default=""),
        sa.Column("series_slug", sa.String(255), server_default=""),
        sa.Column("series_name", sa.String(255), server_default=""),
        sa.Column(
            "product_id", sa.Integer(),
            sa.ForeignKey("products.id"), nullable=True,
        ),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true()),
        sa.Column("source", sa.String(30), server_default="seed"),
        sa.Column("sort_order", sa.Integer(), server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint(
            "site_id", "exact_slug", name="uq_exact_models_site_slug"
        ),
    )
    op.create_index("ix_exact_models_site_id", "exact_models", ["site_id"])
    op.create_index("ix_exact_models_series", "exact_models", ["series_slug"])
    table = sa.table(
        "exact_models",
        sa.column("site_id", sa.Integer),
        sa.column("exact_slug", sa.String),
        sa.column("display_name", sa.String),
        sa.column("series_slug", sa.String),
        sa.column("series_name", sa.String),
        sa.column("is_active", sa.Boolean),
        sa.column("sort_order", sa.Integer),
    )
    op.bulk_insert(table, [
        {
            "site_id": 1, "exact_slug": slug, "display_name": name,
            "series_slug": series, "series_name": series_name,
            "is_active": True, "sort_order": i,
        }
        for i, (slug, name, series, series_name) in enumerate(MODELS)
    ])


def downgrade() -> None:
    op.drop_index("ix_exact_models_series", table_name="exact_models")
    op.drop_index("ix_exact_models_site_id", table_name="exact_models")
    op.drop_table("exact_models")
