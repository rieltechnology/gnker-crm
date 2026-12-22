"""Workflow models — automated follow-up rules (rebuilt from Twenty).

A Workflow is a named rule the worker evaluates on a schedule (see
app/services/workflows.py). Each execution writes one WorkflowRun row,
so the /workflows page can show when each rule last ran and what it did.

The two rules shipped with the migration are the two Twenty workflows:
- stale-opportunity-7d: opportunities untouched for 7+ days get a
  follow-up task (Twenty: CRON daily 00:00, FIND_RECORDS + CREATE_RECORD).
- quote-sample-followup: a quote issued or a sample shipped gets a
  follow-up task due 3 days later (Twenty: DATABASE_EVENT on
  opportunity.stage -> PROPOSAL/MEETING + CREATE_RECORD).
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Workflow(Base):
    __tablename__ = "workflows"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    # Stable key the engine dispatches on, e.g. "stale-opportunity-7d".
    key: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Hours between runs; 0 = every worker cycle.
    interval_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=24)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    runs: Mapped[list["WorkflowRun"]] = relationship(
        back_populates="workflow", cascade="all, delete-orphan"
    )


class WorkflowRun(Base):
    __tablename__ = "workflow_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[int] = mapped_column(
        ForeignKey("workflows.id"), nullable=False
    )
    ran_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    tasks_created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="ok")
    note: Mapped[str] = mapped_column(Text, default="")

    workflow: Mapped["Workflow"] = relationship(back_populates="runs")
