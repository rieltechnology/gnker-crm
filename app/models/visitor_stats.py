"""Visitor stats storage — GA4 / Search Console accounts and caches,
plus the nginx access-log aggregates (port of the WagNest admin panel's
SQLite tables ga4_account, ga4_cache, gsc_account, gsc_cache,
log_state, log_daily, log_daily_ips, log_pages, log_referrers,
log_countries).

Two simplifications vs the reference: one `visitor_accounts` table
serves both providers (provider column "ga4"/"gsc"), and one
`visitor_cache` table holds every cached report (key column, e.g.
"ga4_report_7d", "gsc_report_28d"). Refresh tokens are Fernet
encrypted with app/services/crypto.py, exactly like the mail module.
"""

from datetime import datetime

from sqlalchemy import DateTime, Integer, PrimaryKeyConstraint, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class VisitorAccount(Base):
    """One connected Google account per provider ("ga4" or "gsc").

    `resource` is the GA4 numeric property ID or the Search Console
    site URL (URL-prefix property) the account was connected for.
    """

    __tablename__ = "visitor_accounts"

    provider: Mapped[str] = mapped_column(String(20), primary_key=True)
    email: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    refresh_token_encrypted: Mapped[str] = mapped_column(Text, nullable=False, default="")
    resource: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    connected_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.utcnow)


class VisitorCache(Base):
    """Cached GA4 / Search Console report JSON (6h TTL, same as the
    WagNest panel). `key` is e.g. "ga4_report_7d" or "gsc_report_28d".
    """

    __tablename__ = "visitor_cache"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    data_json: Mapped[str] = mapped_column(Text, nullable=False, default="")
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.utcnow)


class VisitorLogState(Base):
    """Incremental log-parse state (byte offset, inode, totals)."""

    __tablename__ = "visitor_log_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="")


class VisitorLogDaily(Base):
    """Page views per day (Asia/Shanghai)."""

    __tablename__ = "visitor_log_daily"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    pv: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class VisitorLogDailyIp(Base):
    """Distinct (day, IP) pairs — UV is the count of distinct IPs per
    day range. No pv column: presence is the fact."""

    __tablename__ = "visitor_log_daily_ips"
    __table_args__ = (PrimaryKeyConstraint("day", "ip"),)

    day: Mapped[str] = mapped_column(String(10), nullable=False)
    ip: Mapped[str] = mapped_column(String(64), nullable=False)


class VisitorLogPage(Base):
    """Page views per (day, path)."""

    __tablename__ = "visitor_log_pages"
    __table_args__ = (PrimaryKeyConstraint("day", "path"),)

    day: Mapped[str] = mapped_column(String(10), nullable=False)
    path: Mapped[str] = mapped_column(String(500), nullable=False)
    pv: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class VisitorLogReferrer(Base):
    """Page views per (day, referrer domain)."""

    __tablename__ = "visitor_log_referrers"
    __table_args__ = (PrimaryKeyConstraint("day", "domain"),)

    day: Mapped[str] = mapped_column(String(10), nullable=False)
    domain: Mapped[str] = mapped_column(String(200), nullable=False)
    pv: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class VisitorLogCountry(Base):
    """Page views per (day, country code)."""

    __tablename__ = "visitor_log_countries"
    __table_args__ = (PrimaryKeyConstraint("day", "country"),)

    day: Mapped[str] = mapped_column(String(10), nullable=False)
    country: Mapped[str] = mapped_column(String(10), nullable=False)
    pv: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
