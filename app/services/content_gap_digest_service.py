"""Weekly Content Gap digest, aggregated per syllabus Unit (AI-196).

The 30-day dashboard (:mod:`app.services.content_gap_service`) answers "what is
weak right now". This digest answers a different question: "which unit is weak
this week, and is it getting better or worse than last week".

Design decisions worth knowing before changing this file:

* **Only aggregates are stored.** A digest row holds counts, never question text
  and never a student identity (AC-05). The per-turn extraction in
  ``content_gap_service._content_gap_turns`` is reused, but only its counts
  survive into the table.
* **Attribution is a hybrid.** A turn is attributed to a unit by the document it
  cited when that document was explicitly linked to a unit
  (``Document.syllabus_unit_number``). Otherwise the question text is matched
  against the unit titles. Chunk payloads carry no unit number, so there is no
  cheaper path. A turn that matches nothing lands in an "Unassigned" bucket
  rather than being silently dropped, so the totals still add up.
* **The comparison window is computed in the same pass.** ``previous_*`` columns
  are written alongside the current counts, so reading a stored digest never
  needs a second query and the delta cannot drift from its inputs.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.models.chat import ChatMessage, ChatSession, ChatWebConsent
from app.models.content_gap_digest import ContentGapDigest
from app.models.course import Class
from app.models.document import Document, SyllabusUnit
from app.schemas.content_gap import ContentGapDigestResponse, ContentGapDigestUnit
from app.services import content_gap_service
from app.services.chat_consent_index import build_consent_index
from app.services.document_service import STATUS_INDEXED

logger = logging.getLogger(__name__)

UNASSIGNED_TITLE = "Unassigned"

# Same stop words the category matcher uses; a unit title is short enough that
# the same token-overlap approach works without tuning.
_STOP_WORDS = {
    "and",
    "the",
    "in",
    "of",
    "to",
    "for",
    "with",
    "a",
    "an",
    "&",
    "về",
    "và",
    "các",
    "của",
    "cho",
    "là",
}


# --- Window arithmetic -----------------------------------------------------


def digest_window(
    *, now: datetime | None = None, window_days: int | None = None
) -> tuple[datetime, datetime, datetime, datetime]:
    """Return (start, end, previous_start, previous_end) for the digest.

    ``end`` is exclusive and sits at midnight UTC of today, so a window never
    includes a partial day. The previous window is the same length immediately
    before it, which is what makes the delta a true week-over-week comparison.
    """

    days = settings.content_gap_digest_window_days if window_days is None else window_days
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    end = current.replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=days)
    previous_end = start
    previous_start = previous_end - timedelta(days=days)
    return start, end, previous_start, previous_end


# --- Unit attribution ------------------------------------------------------


def _unit_tokens(unit: SyllabusUnit) -> list[str]:
    return [
        word
        for word in re.findall(r"\w+", (unit.unit_title or "").lower())
        if len(word) > 2 and word not in _STOP_WORDS
    ]


def match_unit_for_question(
    question_text: str,
    units: list[SyllabusUnit],
) -> SyllabusUnit | None:
    """Best unit for a question by title token overlap, or ``None``.

    Unlike the category matcher this never falls back to the first unit: an
    unmatched question must stay unmatched so it lands in "Unassigned" instead
    of inflating unit 1.
    """

    if not units:
        return None
    lowered = (question_text or "").lower()
    if not lowered.strip():
        return None

    best: SyllabusUnit | None = None
    best_score = 0
    for unit in units:
        title = (unit.unit_title or "").lower()
        if title and title in lowered:
            return unit
        score = sum(2 for token in _unit_tokens(unit) if token in lowered)
        if score > best_score:
            best, best_score = unit, score
    return best


def _unit_by_document(
    document_ids: list[str],
    document_units: dict[str, int],
    units_by_number: dict[int, SyllabusUnit],
) -> SyllabusUnit | None:
    """First cited document that was explicitly linked to a unit."""

    for document_id in document_ids:
        unit_number = document_units.get(document_id)
        if unit_number is not None and unit_number in units_by_number:
            return units_by_number[unit_number]
    return None


def _load_units(db: Session, class_id: uuid.UUID) -> list[SyllabusUnit]:
    """Active syllabus units for the class, ordered by unit number."""

    return (
        db.query(SyllabusUnit)
        .join(Document, SyllabusUnit.document_id == Document.id)
        .filter(SyllabusUnit.class_id == class_id, Document.status == STATUS_INDEXED)
        .order_by(SyllabusUnit.unit_number.asc())
        .all()
    )


def _load_document_units(db: Session, class_id: uuid.UUID) -> dict[str, int]:
    """document_id -> syllabus_unit_number for materials explicitly linked."""

    rows = (
        db.query(Document.id, Document.syllabus_unit_number)
        .filter(
            Document.class_id == class_id,
            Document.syllabus_unit_number.isnot(None),
        )
        .all()
    )
    return {str(document_id): int(unit_number) for document_id, unit_number in rows}


# --- Counting --------------------------------------------------------------


def _turns_between(
    db: Session,
    class_id: uuid.UUID,
    start: datetime,
    end: datetime,
) -> list[dict[str, Any]]:
    """Deduplicated turns for one window, reusing the dashboard's turn pairing."""

    rows = (
        db.query(ChatMessage, ChatSession)
        .join(ChatSession, ChatMessage.session_id == ChatSession.id)
        .filter(
            ChatSession.class_id == class_id,
            ChatMessage.created_at >= start,
            ChatMessage.created_at < end,
        )
        .order_by(ChatMessage.created_at.asc())
        .all()
    )
    if not rows:
        return []

    sessions: dict[uuid.UUID, list[ChatMessage]] = {}
    session_users: dict[uuid.UUID, uuid.UUID] = {}
    for message, session in rows:
        sessions.setdefault(session.id, []).append(message)
        session_users[session.id] = session.user_id

    message_ids = {message.id for messages in sessions.values() for message in messages}
    consent_rows = (
        db.query(
            ChatWebConsent.session_id,
            ChatWebConsent.user_id,
            ChatWebConsent.assistant_message_id,
            ChatWebConsent.web_message_id,
            ChatWebConsent.status,
        )
        .filter(
            ChatWebConsent.session_id.in_(list(sessions)),
            or_(
                ChatWebConsent.assistant_message_id.in_(message_ids),
                ChatWebConsent.web_message_id.in_(message_ids),
            ),
        )
        .all()
    )
    consents_by_session: dict[uuid.UUID, list[Any]] = {}
    for consent in consent_rows:
        consents_by_session.setdefault(consent.session_id, []).append(consent)

    turns: list[dict[str, Any]] = []
    for session_id, messages in sessions.items():
        owner_id = session_users[session_id]
        consent_index = build_consent_index(
            row for row in consents_by_session.get(session_id, []) if row.user_id == owner_id
        )
        turns.extend(
            content_gap_service._content_gap_turns(messages, consent_index, owner_id=owner_id)
        )
    return turns


def _aggregate(
    turns: list[dict[str, Any]],
    units: list[SyllabusUnit],
    document_units: dict[str, int],
) -> dict[int | None, dict[str, Any]]:
    """Count turns per unit number; ``None`` is the Unassigned bucket."""

    units_by_number = {unit.unit_number: unit for unit in units}
    buckets: dict[int | None, dict[str, Any]] = defaultdict(
        lambda: {"questions": 0, "students": set(), "web": 0}
    )

    for turn in turns:
        unit = _unit_by_document(turn.get("document_ids") or [], document_units, units_by_number)
        if unit is None:
            unit = match_unit_for_question(turn.get("question", ""), units)
        key = unit.unit_number if unit is not None else None
        bucket = buckets[key]
        bucket["questions"] += 1
        bucket["students"].add(turn["user_id"])
        if turn.get("is_web"):
            bucket["web"] += 1

    return buckets


# --- Generation ------------------------------------------------------------


def generate_digest(
    db: Session,
    class_id: uuid.UUID,
    *,
    now: datetime | None = None,
    window_days: int | None = None,
) -> ContentGapDigestResponse:
    """Compute and store the digest for one class, returning the snapshot.

    Idempotent per (class, window): regenerating the same window replaces the
    stored rows instead of duplicating them, so the scheduler can run as often
    as it likes.
    """

    start, end, previous_start, previous_end = digest_window(now=now, window_days=window_days)
    days = (end - start).days

    units = _load_units(db, class_id)
    document_units = _load_document_units(db, class_id)
    units_by_number = {unit.unit_number: unit for unit in units}

    current = _aggregate(_turns_between(db, class_id, start, end), units, document_units)
    previous = _aggregate(
        _turns_between(db, class_id, previous_start, previous_end), units, document_units
    )

    window_end_date = end.date()
    db.query(ContentGapDigest).filter(
        ContentGapDigest.class_id == class_id,
        ContentGapDigest.window_end == window_end_date,
    ).delete(synchronize_session=False)

    generated_at = datetime.now(UTC)
    rows: list[ContentGapDigest] = []
    # Every syllabus unit gets a row, even at zero questions: a teacher needs to
    # see which units are quiet as much as which are loud. The Unassigned bucket
    # only appears when something actually landed in it.
    keys: set[int | None] = set(units_by_number)
    if current.get(None) or previous.get(None):
        keys.add(None)
    for key in keys:
        unit = units_by_number.get(key) if key is not None else None
        current_bucket = current.get(key, {"questions": 0, "students": set(), "web": 0})
        previous_bucket = previous.get(key, {"questions": 0, "students": set(), "web": 0})
        rows.append(
            ContentGapDigest(
                class_id=class_id,
                unit_number=key,
                unit_title=unit.unit_title if unit is not None else UNASSIGNED_TITLE,
                window_end=window_end_date,
                window_days=days,
                question_count=current_bucket["questions"],
                distinct_students=len(current_bucket["students"]),
                web_fallback_count=current_bucket["web"],
                previous_question_count=previous_bucket["questions"],
                previous_distinct_students=len(previous_bucket["students"]),
                created_at=generated_at,
            )
        )

    db.add_all(rows)
    db.commit()

    return _to_response(class_id, rows, start, end, previous_start, previous_end, days)


def _to_response(
    class_id: uuid.UUID,
    rows: list[ContentGapDigest],
    start: datetime,
    end: datetime,
    previous_start: datetime,
    previous_end: datetime,
    days: int,
) -> ContentGapDigestResponse:
    ordered = sorted(
        rows,
        key=lambda row: (
            row.unit_number is None,
            -row.question_count,
            row.unit_number or 0,
        ),
    )
    units = [
        ContentGapDigestUnit(
            unit_number=row.unit_number,
            unit_title=row.unit_title,
            question_count=row.question_count,
            distinct_students=row.distinct_students,
            web_fallback_count=row.web_fallback_count,
            previous_question_count=row.previous_question_count,
            previous_distinct_students=row.previous_distinct_students,
            question_delta=row.question_count - row.previous_question_count,
            student_delta=row.distinct_students - row.previous_distinct_students,
        )
        for row in ordered
    ]
    total_questions = sum(unit.question_count for unit in units)
    total_previous = sum(unit.previous_question_count for unit in units)
    return ContentGapDigestResponse(
        class_id=class_id,
        window_days=days,
        window_start=start,
        window_end=end,
        previous_window_start=previous_start,
        previous_window_end=previous_end,
        total_questions=total_questions,
        total_distinct_students=sum(unit.distinct_students for unit in units),
        total_question_delta=total_questions - total_previous,
        units=units,
        generated_at=datetime.now(UTC),
    )


def read_digest(
    db: Session,
    class_id: uuid.UUID,
    *,
    window_days: int | None = None,
) -> ContentGapDigestResponse | None:
    """Return the most recent stored digest, or ``None`` when none exists yet."""

    days = settings.content_gap_digest_window_days if window_days is None else window_days
    latest_end = (
        db.query(func.max(ContentGapDigest.window_end))
        .filter(ContentGapDigest.class_id == class_id)
        .scalar()
    )
    if latest_end is None:
        return None

    rows = (
        db.query(ContentGapDigest)
        .filter(
            ContentGapDigest.class_id == class_id,
            ContentGapDigest.window_end == latest_end,
        )
        .all()
    )
    end = datetime.combine(latest_end, datetime.min.time(), tzinfo=UTC)
    start = end - timedelta(days=days)
    previous_end = start
    previous_start = previous_end - timedelta(days=days)
    return _to_response(class_id, rows, start, end, previous_start, previous_end, days)


# --- Scheduled pass --------------------------------------------------------


def generate_due_digests(db: Session, *, now: datetime | None = None) -> int:
    """Generate the digest for every class whose current window is not stored.

    Returns the number of classes generated. Cheap when nothing is due: one
    grouped query over the digest table, then no work.
    """

    _, end, _, _ = digest_window(now=now)
    window_end_date: date = end.date()

    class_ids = [row[0] for row in db.query(Class.id).all()]
    if not class_ids:
        return 0

    stored = {
        row[0]
        for row in db.query(ContentGapDigest.class_id)
        .filter(
            ContentGapDigest.window_end == window_end_date,
            ContentGapDigest.class_id.in_(class_ids),
        )
        .distinct()
        .all()
    }

    generated = 0
    for class_id in class_ids:
        if class_id in stored:
            continue
        try:
            generate_digest(db, class_id, now=now)
            generated += 1
        except Exception:
            db.rollback()
            logger.warning("Content gap digest failed for class %s.", class_id, exc_info=True)
    return generated
