"""Customer tags — free-form labels on a company or a person.

One row per (owner, tag name). Exactly one of company_id / person_id
is set (enforced in the profile-rail service, not by a DB constraint,
so the table stays plain varchar/int like the other channel tables).
Tags are internal team labels （国家 / 产品线 / 意向等级 …) shown in
the shared profile rail; they are never sent to customers.
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class CustomerTag(Base):
    __tablename__ = "customer_tags"
    __table_args__ = (
        UniqueConstraint("company_id", "name", name="uq_customer_tag_company"),
        UniqueConstraint("person_id", "name", name="uq_customer_tag_person"),
        Index("ix_customer_tags_company", "company_id"),
        Index("ix_customer_tags_person", "person_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow
    )
