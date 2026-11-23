"""Persist the highest attained skill level during quiz grading (AI-205).

Only the grading transaction writes attainments. The caller of
``grade_attempt(commit=False)`` owns the commit, so submit, auto-submit, lazy
grading and a rollback all keep the score and the attainment together.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.quiz import SKILL_LEVELS, Quiz, QuizAttempt
from app.models.skill import StudentSkillAttainment
from app.services.skill_evaluation import evaluate_quiz_skill_levels


def level_rank(level: str | None) -> int:
    """Rank a canonical level; unknown/legacy values never count as a gain."""
    try:
        return SKILL_LEVELS.index(str(level))
    except (TypeError, ValueError):
        return -1


def _locked_row(
    db: Session, student_id: uuid.UUID, skill_id: uuid.UUID
) -> StudentSkillAttainment | None:
    return db.execute(
        select(StudentSkillAttainment)
        .where(
            StudentSkillAttainment.student_id == student_id,
            StudentSkillAttainment.skill_id == skill_id,
        )
        .with_for_update()
        # The row may already sit in this session's identity map with an older
        # level (e.g. after a previous grading commit). Without populate_existing
        # the ORM returns the cached object and a later, lower attempt could
        # overwrite a level that another session already raised.
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _upsert(
    db: Session,
    *,
    student_id: uuid.UUID,
    skill_id: uuid.UUID,
    level: str,
    attempt_id: uuid.UUID,
    class_id: uuid.UUID | None,
    attained_at: datetime,
) -> bool:
    """Insert or raise the level, never lowering it or replacing stronger evidence."""

    existing = _locked_row(db, student_id, skill_id)
    if existing is None:
        try:
            # The unique index is the concurrency guard. A SAVEPOINT keeps the
            # surrounding grading transaction usable if a competing grading
            # inserted the row first.
            with db.begin_nested():
                db.add(
                    StudentSkillAttainment(
                        id=uuid.uuid4(),
                        student_id=student_id,
                        skill_id=skill_id,
                        level=level,
                        attempt_id=attempt_id,
                        class_id=class_id,
                        attained_at=attained_at,
                    )
                )
                db.flush()
            return True
        except IntegrityError:
            existing = _locked_row(db, student_id, skill_id)
            if existing is None:
                raise

    if level_rank(level) <= level_rank(existing.level):
        return False
    existing.level = level
    existing.attempt_id = attempt_id
    existing.class_id = class_id
    existing.attained_at = attained_at
    db.flush()
    return True


def _skill_sort_key(item: tuple[str, dict[str, Any]]):
    """Canonical lock order: sort by skill UUID, not by question order."""
    try:
        return (0, uuid.UUID(str(item[0])))
    except ValueError:
        return (1, str(item[0]))


def record_attempt_attainments(
    db: Session,
    quiz: Quiz,
    attempt: QuizAttempt,
    answers_by_qid: dict[uuid.UUID, Any],
    *,
    evaluated: dict[str, dict[str, Any]] | None = None,
) -> int:
    """Write every skill the attempt actually attained; return the changed count."""

    results = (
        evaluated
        if evaluated is not None
        else evaluate_quiz_skill_levels(db, quiz, answers_by_qid)
    )
    attained_at = attempt.graded_at or datetime.now(UTC)
    changed = 0
    # Two attempts from the same student may list the same skills in a
    # different question order; a fixed UUID order keeps the row locks in the
    # same order and avoids a batch deadlock.
    for skill_key, result in sorted(results.items(), key=_skill_sort_key):
        level = result.get("achieved_level")
        if not level or level == "NONE":
            continue
        try:
            skill_id = uuid.UUID(str(skill_key))
        except ValueError:
            continue
        if _upsert(
            db,
            student_id=attempt.student_id,
            skill_id=skill_id,
            level=level,
            attempt_id=attempt.id,
            class_id=quiz.class_id,
            attained_at=attained_at,
        ):
            changed += 1
    return changed
