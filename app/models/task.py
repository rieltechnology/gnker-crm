"""Task model — a follow-up or reminder, optionally linked to a record."""

import enum
from datetime import date, datetime

from sqlalchemy import Date, DateTime, Enum, Index, String, Text, Integer, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class TaskStatus(str, enum.Enum):
    OPEN = "open"
    DONE = "done"


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        # Follow-up lookups by linked record; task lists by status/due.
        Index("ix_tasks_related", "related_type", "related_id"),
        Index("ix_tasks_status_due", "status", "due_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[TaskStatus] = mapped_column(
        Enum(TaskStatus), default=TaskStatus.OPEN, nullable=False
    )
    due_date: Mapped[date | None] = mapped_column(Date)
    # Optional link to the record this task is about, e.g. ("opportunity", 12).
    related_type: Mapped[str] = mapped_column(String(50), default="")
    related_id: Mapped[int | None] = mapped_column()
    owner: Mapped[str] = mapped_column(String(255), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    # high / normal / low (plain varchar, colour-coded in the UI).
    priority: Mapped[str] = mapped_column(String(10), default="normal")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
