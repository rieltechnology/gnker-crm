"""User model — login accounts for the CRM itself.

Roles: admin （老板， everything), manager （主管， all site data except
price tables / bank / settings), sales （业务员， own records + unassigned
pool only), readonly （只读， own/pool view, no writes). Legacy "member"
rows are migrated to manager; the enum keeps MEMBER for compatibility.
Role is stored as a plain varchar value (native_enum=False) so adding
roles never needs a Postgres enum-type alteration.
"""

import enum
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class UserRole(str, enum.Enum):
    ADMIN = "admin"
    MANAGER = "manager"
    SALES = "sales"
    READONLY = "readonly"
    MEMBER = "member"  # legacy, treated as manager


ROLE_LABELS = {
    "admin": "老板",
    "manager": "主管",
    "sales": "业务员",
    "readonly": "只读",
    "member": "主管",
}


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    role: Mapped[UserRole] = mapped_column(
        Enum(
            UserRole,
            native_enum=False,
            values_callable=lambda e: [m.value for m in e],
        ),
        default=UserRole.MANAGER,
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    @property
    def effective_role(self) -> str:
        value = self.role.value if isinstance(self.role, UserRole) else str(self.role)
        return "manager" if value == "member" else value

    @property
    def role_label(self) -> str:
        return ROLE_LABELS.get(self.effective_role, self.effective_role)

    @property
    def is_admin(self) -> bool:
        return self.effective_role == "admin"

    @property
    def is_manager_or_admin(self) -> bool:
        return self.effective_role in ("admin", "manager")

    @property
    def is_sales(self) -> bool:
        return self.effective_role == "sales"

    @property
    def is_readonly(self) -> bool:
        return self.effective_role == "readonly"

    @property
    def sees_own_only(self) -> bool:
        """Sales/readonly are ownership-filtered server-side."""
        return self.effective_role in ("sales", "readonly")
