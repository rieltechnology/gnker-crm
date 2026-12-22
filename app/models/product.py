"""Product model — the sellable catalogue.

Products are picked as line items on quotes. Prices here are the default
selling prices; a quote line can always override the unit price.

The master-data fields (WordPress page binding + structured specs) feed
the 产品资料与认证库 section. They are maintained in the CRM only: the
hourly website sync updates name/category/spec and fills an empty
``wp_slug`` from the listing card link, but never overwrites specs,
binding edits or prices. Every spec field is optional — empty means
"not yet filled / 待定", never a guessed value.
"""

from datetime import datetime

from sqlalchemy import DateTime, Integer, Numeric, String, Text, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# Structured spec fields, in display order: (attribute, Chinese label,
# input kind). Option-list fields are free text, one option per line.
# Order: AIO hardware (incl. OS/I/O), presenter hardware, commercial.
SPEC_FIELDS = (
    ("screen_size", "屏幕尺寸", "text"),
    ("resolution", "分辨率", "text"),
    ("cpu_options", "处理器选项", "textarea"),
    ("memory_options", "内存选项", "textarea"),
    ("storage_options", "存储选项", "textarea"),
    ("os_options", "操作系统选项", "textarea"),
    ("io_ports", "I/O 接口", "textarea"),
    ("wireless_range", "无线控制距离", "text"),
    ("laser_range", "激光距离", "text"),
    ("controls", "控制功能", "textarea"),
    ("power_battery", "供电/电池", "text"),
    ("connectivity", "连接方式", "text"),
    ("warranty", "保修", "text"),
    ("certifications", "认证", "textarea"),
    ("moq", "MOQ（最小起订量）", "number"),
    ("sample_lead_time", "打样交期", "text"),
    ("production_lead_time", "大货交期", "text"),
    ("carton_size", "外箱尺寸", "text"),
    ("gross_weight", "外箱毛重", "text"),
)

# Product-type-specific spec groups. The completeness denominator only
# counts a group when the product's category implies it or the product
# actually uses it, so a presenter is not penalized for empty AIO
# fields (and vice versa). Everything outside both groups is shared.
AIO_SPEC_ATTRS = (
    "screen_size", "resolution", "cpu_options", "memory_options",
    "storage_options",
)
PRESENTER_SPEC_ATTRS = (
    "wireless_range", "laser_range", "controls", "power_battery",
    "connectivity", "warranty", "certifications",
)
# Category labels assigned by the website sync (see product_sync).
_CATEGORY_SPEC_GROUP = {
    "All-in-One PC": AIO_SPEC_ATTRS,
    "Remote": PRESENTER_SPEC_ATTRS,
}


class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Internal SKU, unique.
    sku: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    category: Mapped[str] = mapped_column(String(100), default="")
    # Spec / description, e.g. "Wireless presenter, 100m range, black".
    spec: Mapped[str] = mapped_column(Text, default="")
    unit: Mapped[str] = mapped_column(String(20), default="pc")
    default_price: Mapped[float | None] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    notes: Mapped[str] = mapped_column(Text, default="")

    # ---- Master data: website binding (Phase 2 syncs against these) ----
    wp_page_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    wp_slug: Mapped[str] = mapped_column(String(255), default="")

    # ---- Master data: structured specs (all optional) ----
    screen_size: Mapped[str] = mapped_column(String(100), default="")
    resolution: Mapped[str] = mapped_column(String(100), default="")
    cpu_options: Mapped[str] = mapped_column(Text, default="")
    memory_options: Mapped[str] = mapped_column(Text, default="")
    storage_options: Mapped[str] = mapped_column(Text, default="")
    # Presenter （翻页笔） hardware specs.
    wireless_range: Mapped[str] = mapped_column(String(100), default="")
    laser_range: Mapped[str] = mapped_column(String(100), default="")
    controls: Mapped[str] = mapped_column(Text, default="")
    power_battery: Mapped[str] = mapped_column(String(255), default="")
    connectivity: Mapped[str] = mapped_column(String(255), default="")
    warranty: Mapped[str] = mapped_column(String(100), default="")
    certifications: Mapped[str] = mapped_column(Text, default="")
    os_options: Mapped[str] = mapped_column(Text, default="")
    io_ports: Mapped[str] = mapped_column(Text, default="")
    moq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sample_lead_time: Mapped[str] = mapped_column(String(100), default="")
    production_lead_time: Mapped[str] = mapped_column(String(100), default="")
    carton_size: Mapped[str] = mapped_column(String(255), default="")
    gross_weight: Mapped[str] = mapped_column(String(100), default="")

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    assets: Mapped[list["ProductAsset"]] = relationship(
        back_populates="product", cascade="all, delete-orphan"
    )

    def _spec_filled(self, attr: str) -> bool:
        value = getattr(self, attr)
        if value is None:
            return False
        return not (isinstance(value, str) and not value.strip())

    @property
    def specs_filled(self) -> int:
        """How many structured spec fields carry a value."""
        return sum(
            1 for attr, _label, _kind in SPEC_FIELDS
            if self._spec_filled(attr)
        )

    @property
    def specs_total(self) -> int:
        """Completeness denominator: shared fields plus each
        product-type group that applies to this product (by category,
        or because a field in the group is filled). With no signal at
        all, both groups count."""
        grouped = set(AIO_SPEC_ATTRS) | set(PRESENTER_SPEC_ATTRS)
        total = sum(
            1 for attr, _label, _kind in SPEC_FIELDS if attr not in grouped
        )
        implied = _CATEGORY_SPEC_GROUP.get((self.category or "").strip())
        relevant = [
            group for group in (AIO_SPEC_ATTRS, PRESENTER_SPEC_ATTRS)
            if group is implied
            or any(self._spec_filled(attr) for attr in group)
        ]
        if not relevant:
            relevant = [AIO_SPEC_ATTRS, PRESENTER_SPEC_ATTRS]
        return total + sum(len(group) for group in relevant)

    @property
    def wp_bound(self) -> bool:
        return bool(self.wp_page_id or (self.wp_slug or "").strip())
