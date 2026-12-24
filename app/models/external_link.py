"""External link platform model — the backlink / directory registry.

One row per platform the team registers or lists the business on, with its
review status and the value judgement for that platform.
"""

import enum
from datetime import datetime

from sqlalchemy import DateTime, Enum, String, Text, Integer, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class LinkStatus(str, enum.Enum):
    """Registration / listing status of a platform."""

    LIVE = "已上线"
    PENDING = "待审核"
    TO_REGISTER = "待注册"
    QUEUED = "排队中"
    SKIPPED = "已跳过"


class LinkValue(str, enum.Enum):
    """Value judgement for the platform."""

    HIGH = "高"
    MEDIUM = "中"
    LOW = "低"
    NONE = "无"


class LinkSite(str, enum.Enum):
    """Which of our sites this platform listing promotes.

    Twenty kept this as a structured field (suoShuZhanDian:
    CSOMALL / GNKER / QI_TA); the migration to gnker-crm folded it
    into the notes text ("所属站点：…"), so the /links page could
    not tell a CSOMALL listing from a GNKER one. The value is the
    site's domain, which is what the /links page shows. Stored in
    Postgres as the member name (CSOMALL / GNKER), like
    LinkStatus / LinkValue.
    """

    CSOMALL = "csomall.com"
    GNKER = "gnker.com"


class ExternalLinkPlatform(Base):
    __tablename__ = "external_link_platforms"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(String(1000), default="")
    status: Mapped[LinkStatus] = mapped_column(
        Enum(LinkStatus), default=LinkStatus.QUEUED, nullable=False
    )
    value: Mapped[LinkValue] = mapped_column(
        Enum(LinkValue), default=LinkValue.MEDIUM, nullable=False
    )
    site: Mapped[LinkSite] = mapped_column(
        Enum(LinkSite), default=LinkSite.CSOMALL, nullable=False
    )
    notes: Mapped[str] = mapped_column(Text, default="")
    # Registration account for this platform. The password itself is
    # NEVER stored here (no plaintext, no encrypted copy): it lives in
    # the Secure Vault, and only the vault reference + status are kept
    # so Muse knows where to fetch it without asking each time.
    reg_email: Mapped[str] = mapped_column(String(255), default="")
    reg_username: Mapped[str] = mapped_column(String(255), default="")
    vault_ref: Mapped[str] = mapped_column(String(255), default="")

    @property
    def password_status(self) -> str:
        return "已存保险库" if self.vault_ref else "未存"
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


# One unified registration account per site (owner ruling 2026-12-24):
# entered once at the top of /links, not per platform card. The site
# key is the domain; WagNest has an account slot even though no
# platform rows carry it yet.
ACCOUNT_SITES = [
    ("csomall.com", "CSOMALL"),
    ("gnker.com", "GNKER"),
    ("wagnestco.com", "WagNest"),
]


class LinkSiteAccount(Base):
    """Unified external-link registration account for one site.

    Password itself is NEVER stored (no plaintext, no encrypted
    copy): it lives in the Secure Vault; only the vault reference
    + derived status are kept.
    """

    __tablename__ = "link_site_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    site: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    reg_email: Mapped[str] = mapped_column(String(255), default="")
    reg_username: Mapped[str] = mapped_column(String(255), default="")
    vault_ref: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    @property
    def password_status(self) -> str:
        return "已存保险库" if self.vault_ref else "未存"
