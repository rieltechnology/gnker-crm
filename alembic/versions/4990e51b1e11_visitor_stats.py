"""Visitor stats tables (GA4 + Search Console accounts/caches, nginx
log aggregates).

Revision ID: 4990e51b1e11
Revises: 903028129261
Create Date: 2026-11-30

Port of the WagNest admin panel's SQLite tables (ga4_account,
ga4_cache, gsc_account, gsc_cache, log_state, log_daily,
log_daily_ips, log_pages, log_referrers, log_countries), with two
simplifications: one `visitor_accounts` table serves both providers
(provider "ga4"/"gsc"), and one `visitor_cache` table holds every
cached report (key "ga4_report_7d" / "gsc_report_28d" etc.). Pure DDL,
no data migration.
"""

revision = "4990e51b1e11"
down_revision = "903028129261"
branch_labels = None
depends_on = None


import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.create_table(
        "visitor_accounts",
        sa.Column("provider", sa.String(20), primary_key=True),
        sa.Column("email", sa.String(200), nullable=False, server_default=""),
        sa.Column("refresh_token_encrypted", sa.Text(), nullable=False, server_default=""),
        sa.Column("resource", sa.String(200), nullable=False, server_default=""),
        sa.Column("connected_at", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "visitor_cache",
        sa.Column("key", sa.String(100), primary_key=True),
        sa.Column("data_json", sa.Text(), nullable=False, server_default=""),
        sa.Column("fetched_at", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "visitor_log_state",
        sa.Column("key", sa.String(100), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False, server_default=""),
    )
    op.create_table(
        "visitor_log_daily",
        sa.Column("day", sa.String(10), primary_key=True),
        sa.Column("pv", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "visitor_log_daily_ips",
        sa.Column("day", sa.String(10), nullable=False),
        sa.Column("ip", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("day", "ip"),
    )
    op.create_table(
        "visitor_log_pages",
        sa.Column("day", sa.String(10), nullable=False),
        sa.Column("path", sa.String(500), nullable=False),
        sa.Column("pv", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("day", "path"),
    )
    op.create_table(
        "visitor_log_referrers",
        sa.Column("day", sa.String(10), nullable=False),
        sa.Column("domain", sa.String(200), nullable=False),
        sa.Column("pv", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("day", "domain"),
    )
    op.create_table(
        "visitor_log_countries",
        sa.Column("day", sa.String(10), nullable=False),
        sa.Column("country", sa.String(10), nullable=False),
        sa.Column("pv", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("day", "country"),
    )


def downgrade() -> None:
    op.drop_table("visitor_log_countries")
    op.drop_table("visitor_log_referrers")
    op.drop_table("visitor_log_pages")
    op.drop_table("visitor_log_daily_ips")
    op.drop_table("visitor_log_daily")
    op.drop_table("visitor_log_state")
    op.drop_table("visitor_cache")
    op.drop_table("visitor_accounts")
