"""Note model — one communication / follow-up record for a company.

Notes are the human-written half of a company's timeline (calls, meetings,
emails logged by hand, free-form remarks). The other half — opportunities,
quotes, samples, tasks — is derived from those records. Mail sent through
the mail module (phase 3) will appear on the timeline too; until then the
timeline honestly shows only what exists here.
"""

import enum
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, String, Text, Integer
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class NoteType(str, enum.Enum):
    """Kind of communication."""

    CALL = "电话"
    MEETING = "会议"
    EMAIL = "邮件"
    NOTE = "备注"


class Note(Base):
    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sites.id"), default=1, index=True
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), nullable=False, index=True
    )
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    opportunity_id: Mapped[int | None] = mapped_column(
        ForeignKey("opportunities.id"), index=True
    )
    type: Mapped[NoteType] = mapped_column(
        Enum(NoteType), default=NoteType.NOTE, nullable=False
    )
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    author_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # When the communication happened (defaults to now; back-dating allowed).
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    company: Mapped["Company"] = relationship(back_populates="timeline_notes")
    person: Mapped["Person | None"] = relationship()
    opportunity: Mapped["Opportunity | None"] = relationship()
