"""Persistent snapshot cache for the Content Gap dashboard (L2 cache across restarts)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ContentGapDashboardCache(Base):
    """Stores the latest synthesized ContentGapDashboardResponse per (class_id, window_days).

    Keyed by a deterministic SHA-256 fingerprint of class chats, active tickets,
    syllabus units, latest unit material uploads, and enrollment count so any
    real state change immediately invalidates the cached snapshot.
    """

    __tablename__ = "content_gap_dashboard_cache"
    __table_args__ = (
        UniqueConstraint(
            "class_id",
            "window_days",
            name="uq_content_gap_dashboard_cache_class_window",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    class_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("class.id", ondelete="CASCADE"), nullable=False, index=True
    )
    window_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    fingerprint: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
