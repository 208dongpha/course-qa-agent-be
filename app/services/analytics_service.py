"""Aggregate chat activity for the teacher analytics page (AI-214).

Every number here is computed in SQL — never by counting a paginated page on
the client (AC-02). The module is deliberately independent from
``content_gap_service`` so a change there cannot silently break this page.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import and_, case, func, not_, select
from sqlalchemy.orm import Session

from app.models.chat import ChatMessage, ChatSession
from app.models.course import Class, Enrollment
from app.schemas.analytics import (
    AnalyticsTotals,
    AnalyticsWindow,
    AnswerQuality,
    ClassAnalyticsRead,
    QuestionPoint,
    QuestionsOverTime,
)

ALLOWED_DAYS = (7, 30, 90)
_NO_EVIDENCE_PREFIX = "I could not find enough evidence in this class's materials"


def _is_real_answer():
    """SQL predicate matching genuine ASSISTANT answers (excluding refusal / web-consent prompts)."""
    return and_(
        ChatMessage.role == "ASSISTANT",
        ChatMessage.excluded_from_context.is_(False),
        not_(ChatMessage.content.startswith(_NO_EVIDENCE_PREFIX)),
    )


# ============================================================================
# Public entry point
# ============================================================================


def build_class_analytics(db: Session, clazz: Class, days: int = 30) -> ClassAnalyticsRead:
    """Build the whole analytics payload for one class in one pass."""
    if days not in ALLOWED_DAYS:
        raise ValueError(f"days must be one of {ALLOWED_DAYS}")

    now = datetime.now(UTC)
    # Calendar-align the window so the chart has exactly ``days`` points,
    # ending today. A teacher reading "30 days" expects 30 points.
    first_day = now.date() - timedelta(days=days - 1)
    since = datetime.combine(first_day, time.min, tzinfo=UTC)

    session_ids = select(ChatSession.id).where(ChatSession.class_id == clazz.id)

    totals = _aggregate_totals(db, clazz, session_ids, since)
    over_time = _aggregate_questions_over_time(db, session_ids, since, now, first_day)
    quality = _aggregate_answer_quality(db, session_ids, since)

    return ClassAnalyticsRead(
        class_id=clazz.id,
        generated_at=now,
        window=AnalyticsWindow(days=days, from_=since, to=now),
        is_empty=totals.questions == 0,
        totals=totals,
        questions_over_time=over_time,
        answer_quality=quality,
    )


# ============================================================================
# Totals
# ============================================================================


def _aggregate_totals(db: Session, clazz: Class, session_ids, since: datetime) -> AnalyticsTotals:
    """One conditional-sum query for message counts, two counts for people.

    ``case(...)`` is used instead of ``func.count().filter(...)`` because the
    test suite runs on SQLite, which does not support the FILTER clause.
    """
    real_answer = _is_real_answer()
    row = db.execute(
        select(
            func.sum(case((ChatMessage.role == "USER", 1), else_=0)),
            func.sum(case((real_answer, 1), else_=0)),
            func.sum(
                case(
                    (
                        and_(real_answer, ChatMessage.used_web_search.is_(True)),
                        1,
                    ),
                    else_=0,
                )
            ),
        ).where(
            ChatMessage.session_id.in_(session_ids),
            ChatMessage.created_at >= since,
        )
    ).one()

    # Count only ACTIVE enrolled students who actually asked at least one question
    # inside the selected time window (never teachers/admins or out-of-window chats).
    distinct_students = (
        db.scalar(
            select(func.count(func.distinct(ChatSession.user_id)))
            .join(ChatMessage, ChatMessage.session_id == ChatSession.id)
            .join(
                Enrollment,
                and_(
                    Enrollment.class_id == clazz.id,
                    Enrollment.student_id == ChatSession.user_id,
                    Enrollment.status == "ACTIVE",
                ),
            )
            .where(
                ChatSession.class_id == clazz.id,
                ChatMessage.role == "USER",
                ChatMessage.created_at >= since,
            )
        )
        or 0
    )

    enrolled = (
        db.scalar(
            select(func.count(Enrollment.id)).where(
                Enrollment.class_id == clazz.id,
                Enrollment.status == "ACTIVE",
            )
        )
        or 0
    )

    return AnalyticsTotals(
        questions=int(row[0] or 0),
        answers=int(row[1] or 0),
        distinct_students=int(distinct_students),
        enrolled_students=int(enrolled),
        web_fallback_answers=int(row[2] or 0),
    )


# ============================================================================
# Questions over time
# ============================================================================


def _aggregate_questions_over_time(
    db: Session, session_ids, since: datetime, now: datetime, first_day: date
) -> QuestionsOverTime:
    """GROUP BY day, then fill the gaps so the chart has one point per day.

    ``func.date()`` returns a ``date`` on PostgreSQL but a ``str`` on SQLite,
    so the key is normalised with ``str()`` before it is used as a dict key.
    """
    real_answer = _is_real_answer()
    rows = db.execute(
        select(
            func.date(ChatMessage.created_at).label("d"),
            func.sum(case((ChatMessage.role == "USER", 1), else_=0)),
            func.sum(case((real_answer, 1), else_=0)),
        )
        .where(
            ChatMessage.session_id.in_(session_ids),
            ChatMessage.created_at >= since,
        )
        .group_by("d")
    ).all()

    by_day: dict[str, tuple[int, int]] = {
        str(row[0]): (int(row[1] or 0), int(row[2] or 0)) for row in rows
    }

    points: list[QuestionPoint] = []
    cursor = first_day
    last_day = now.date()
    while cursor <= last_day:
        questions, answers = by_day.get(cursor.isoformat(), (0, 0))
        points.append(QuestionPoint(date=cursor, questions=questions, answers=answers))
        cursor += timedelta(days=1)

    return QuestionsOverTime(points=points)


# ============================================================================
# Answer quality
# ============================================================================


def _aggregate_answer_quality(db: Session, session_ids, since: datetime) -> AnswerQuality:
    """Like/dislike distribution over genuine ASSISTANT answers in the window.

    Excludes refusal / web-consent prompts (``excluded_from_context = True``) so
    unanswered no-evidence messages do not inflate ``no_feedback``.
    """
    row = db.execute(
        select(
            func.sum(case((ChatMessage.feedback == "helpful", 1), else_=0)),
            func.sum(case((ChatMessage.feedback == "not_helpful", 1), else_=0)),
            func.sum(case((ChatMessage.feedback.is_(None), 1), else_=0)),
        ).where(
            ChatMessage.session_id.in_(session_ids),
            _is_real_answer(),
            ChatMessage.created_at >= since,
        )
    ).one()

    helpful = int(row[0] or 0)
    not_helpful = int(row[1] or 0)
    no_feedback = int(row[2] or 0)
    rated = helpful + not_helpful

    return AnswerQuality(
        helpful=helpful,
        not_helpful=not_helpful,
        no_feedback=no_feedback,
        helpful_rate=round(helpful / rated, 3) if rated else 0.0,
    )
