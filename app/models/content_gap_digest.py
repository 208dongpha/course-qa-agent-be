"""Weekly Content Gap digest rows, aggregated per syllabus Unit (AI-196).

The digest is a snapshot, not a live view: one row per (class, window, unit)
written when the digest is generated. Only counts are stored — never question
text and never a student identity — so the table can be read by any teacher
without exposing what an individual student asked.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ContentGapDigest(Base):
    """One unit's aggregate for one digest window of one class.

    ``window_end`` is the exclusive end of the window and ``window_days`` is the
    configured length, so a row is self-describing: the previous window is
    ``window_end - window_days`` to ``window_end``. ``previous_*`` columns hold
    the comparison window's counts, computed in the same pass so a stored digest
    never needs a second query to show the week-over-week delta.
    """

    __tablename__ = "content_gap_digest"
    __table_args__ = (
        UniqueConstraint(
            "class_id",
            "window_end",
            "unit_number",
            name="uq_content_gap_digest_class_window_unit",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    class_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("class.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Null when the class has no syllabus roadmap yet; the digest then reports a
    # single "Unassigned" bucket rather than inventing a unit.
    unit_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    unit_title: Mapped[str] = mapped_column(String(255), nullable=False)

    window_end: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    window_days: Mapped[int] = mapped_column(Integer, nullable=False)

    question_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    distinct_students: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    web_fallback_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    previous_question_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    previous_distinct_students: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
