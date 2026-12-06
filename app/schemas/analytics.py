"""Pydantic schemas for the teacher analytics page (AI-214).

Every field here is produced by ``app.services.analytics_service`` from real
backend aggregates — the client never counts a paginated page (AC-02).
"""

from __future__ import annotations

import uuid
from datetime import date as date_type
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AnalyticsWindow(BaseModel):
    """The exact trailing window the aggregates were computed over."""

    days: int = Field(..., description="Window size in days (7, 30 or 90)")
    # ``from`` is a Python keyword, so the attribute is ``from_`` and the wire
    # name stays ``from``. ``validate_by_name`` lets the service construct it
    # with ``from_=`` while clients still send/read ``from``.
    from_: datetime = Field(..., alias="from", description="Inclusive lower bound")
    to: datetime = Field(..., description="Upper bound (request time)")

    model_config = ConfigDict(validate_by_name=True, validate_by_alias=True)


class AnalyticsTotals(BaseModel):
    """Headline counters for the window."""

    questions: int = Field(default=0, ge=0, description="USER messages in the window")
    answers: int = Field(default=0, ge=0, description="ASSISTANT messages in the window")
    distinct_students: int = Field(default=0, ge=0, description="Students who asked at least once")
    enrolled_students: int = Field(default=0, ge=0, description="Active enrollments in the class")
    web_fallback_answers: int = Field(default=0, ge=0, description="Answers that used a web search")


class QuestionPoint(BaseModel):
    """One day of the questions-over-time series."""

    # ``date`` is imported as ``date_type`` so the field name can stay ``date``
    # on the wire (same pattern as app/schemas/handover.py).
    date: date_type = Field(..., description="Calendar day")
    questions: int = Field(default=0, ge=0)
    answers: int = Field(default=0, ge=0)


class QuestionsOverTime(BaseModel):
    """Dense daily series — the backend fills days with no activity."""

    granularity: Literal["day"] = "day"
    points: list[QuestionPoint] = Field(default_factory=list)


class AnswerQuality(BaseModel):
    """Like/dislike distribution over the answers in the window."""

    helpful: int = Field(default=0, ge=0)
    not_helpful: int = Field(default=0, ge=0)
    no_feedback: int = Field(default=0, ge=0, description="Answers nobody rated")
    helpful_rate: float = Field(
        default=0.0, ge=0.0, le=1.0, description="helpful / (helpful + not_helpful)"
    )


class ClassAnalyticsRead(BaseModel):
    """Full payload for the teacher analytics page."""

    class_id: uuid.UUID
    generated_at: datetime
    window: AnalyticsWindow
    is_empty: bool = Field(
        default=False, description="True when the class had no questions in the window (AC-04)"
    )
    totals: AnalyticsTotals = Field(default_factory=AnalyticsTotals)
    questions_over_time: QuestionsOverTime = Field(default_factory=QuestionsOverTime)
    answer_quality: AnswerQuality = Field(default_factory=AnswerQuality)
