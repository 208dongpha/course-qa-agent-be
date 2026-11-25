"""Teacher review, approval, and Excel export of a quiz (AI-151)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.quiz import Quiz, QuizOption, QuizQuestion
from app.models.user import User
from app.schemas.quiz import QuizQuestionCreate, QuizUpdate
from app.services.quiz_excel import FILL_IN_BLANK_ANSWERS_KEY

EDITABLE_STATUS = "DRAFT"
APPROVED_STATUS = "PUBLISHED"


@dataclass(frozen=True)
class QuestionValidationMetadata:
    """Server-owned validation metadata; never populated from authoring payloads."""

    confidence: float | None = None
    validation_flags: Sequence[str] = ()


class QuizStateError(ValueError):
    """The quiz is not in a state that allows the requested operation."""


def get_quiz(db: Session, class_id: uuid.UUID, quiz_id: uuid.UUID) -> Quiz | None:
    """Fetch a quiz only when it belongs to ``class_id``."""
    return db.scalar(
        select(Quiz)
        .where(Quiz.id == quiz_id, Quiz.class_id == class_id)
        .options(
            selectinload(Quiz.questions).selectinload(QuizQuestion.options),
            selectinload(Quiz.questions).selectinload(QuizQuestion.skill),
        )
    )


def get_question(quiz: Quiz, question_id: uuid.UUID) -> QuizQuestion | None:
    for question in quiz.questions:
        if question.id == question_id:
            return question
    return None


def _require_draft(quiz: Quiz) -> None:
    if quiz.status != EDITABLE_STATUS:
        raise QuizStateError("Only a draft quiz can be edited.")


def _apply_question_payload(
    db: Session,
    question: QuizQuestion,
    data: QuizQuestionCreate,
    metadata: QuestionValidationMetadata | None = None,
) -> None:
    """Copy a validated payload onto an existing question, replacing its options.

    ``metadata`` is only passed by trusted server-side regeneration. Manual
    authoring leaves it as ``None``, so callers cannot forge or clear the
    validation flags through a create/edit request.

    Old options are deleted and flushed first: ``uq_quiz_question_option_label``
    would otherwise collide while the replacement rows are inserted.
    """
    question.question_type = data.question_type
    question.question = data.question
    question.points = data.points
    question.difficulty = data.difficulty
    question.skill_id = data.skill_id
    question.explanation = data.explanation
    question.rubric = data.rubric
    question.source_reference = data.source_reference
    if metadata is not None:
        question.confidence = metadata.confidence
        question.validation_flags = list(metadata.validation_flags) or None

    grading_config = dict(data.grading_config or {})
    if data.question_type == "FILL_IN_BLANK":
        grading_config[FILL_IN_BLANK_ANSWERS_KEY] = list(data.correct_answers)
    question.grading_config = grading_config or None

    if question.options:
        question.options.clear()
        db.flush()

    question.options = [
        QuizOption(
            option_label=option.option_label,
            option_text=option.option_text,
            is_correct=option.is_correct,
            order_index=index,
        )
        for index, option in enumerate(data.options)
    ]


def _new_question(
    db: Session, quiz_id: uuid.UUID, data: QuizQuestionCreate, order_index: int
) -> QuizQuestion:
    question = QuizQuestion(quiz_id=quiz_id, order_index=order_index)
    _apply_question_payload(db, question, data)
    return question


def _resequence(quiz: Quiz) -> None:
    for index, question in enumerate(sorted(quiz.questions, key=lambda q: q.order_index)):
        question.order_index = index


def update_metadata(db: Session, quiz: Quiz, payload: QuizUpdate) -> Quiz:
    _require_draft(quiz)
    changes = payload.model_dump(exclude_unset=True)

    # AI-153 shipped a "passing score (%)" field; keep accepting that payload
    # but store it in the new percentage column.
    legacy_passing_score = changes.pop("passing_score", None)
    if (
        legacy_passing_score is not None
        and "passing_percentage" not in changes
    ):
        changes["passing_percentage"] = legacy_passing_score

    # The request may carry only one bound; validate the merged window so a
    # PATCH cannot turn a valid quiz into opens_at >= closes_at.
    opens_at = changes.get("opens_at", quiz.opens_at)
    closes_at = changes.get("closes_at", quiz.closes_at)
    if (
        opens_at is not None
        and closes_at is not None
        and _utc(opens_at) >= _utc(closes_at)
    ):
        raise QuizStateError("opens_at must be earlier than closes_at.")

    for field, value in changes.items():
        setattr(quiz, field, value)

    if "passing_percentage" in changes:
        if quiz.passing_percentage is None:
            quiz.passing_percentage = 50.0
        if not 0 <= float(quiz.passing_percentage) <= 100:
            raise QuizStateError("passing_percentage must be between 0 and 100.")
        total_points = sum(float(question.points or 0) for question in quiz.questions)
        quiz.passing_score = round(total_points * float(quiz.passing_percentage) / 100, 2)

    db.commit()
    db.refresh(quiz)
    return quiz


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def add_question(db: Session, quiz: Quiz, data: QuizQuestionCreate) -> Quiz:
    _require_draft(quiz)
    next_index = max((q.order_index for q in quiz.questions), default=-1) + 1
    quiz.questions.append(_new_question(db, quiz.id, data, next_index))
    db.commit()
    db.refresh(quiz)
    return quiz


def replace_question(
    db: Session,
    quiz: Quiz,
    question: QuizQuestion,
    data: QuizQuestionCreate,
    *,
    metadata: QuestionValidationMetadata | None = None,
) -> Quiz:
    _require_draft(quiz)
    _apply_question_payload(db, question, data, metadata)
    db.commit()
    db.refresh(quiz)
    return quiz


def delete_question(db: Session, quiz: Quiz, question: QuizQuestion) -> Quiz:
    _require_draft(quiz)
    quiz.questions.remove(question)
    db.flush()
    _resequence(quiz)
    db.commit()
    db.refresh(quiz)
    return quiz


def approve(db: Session, quiz: Quiz, approver: User) -> Quiz:
    if quiz.status != EDITABLE_STATUS:
        raise QuizStateError("Only a draft quiz can be approved.")
    if not quiz.questions:
        raise QuizStateError("Only a draft quiz with at least one question can be approved.")
    total_points = sum(float(question.points or 0) for question in quiz.questions)
    if total_points <= 0:
        raise QuizStateError("Quiz max score must be greater than zero.")
    if quiz.passing_percentage is None:
        quiz.passing_percentage = 50.0
    if not 0 <= float(quiz.passing_percentage) <= 100:
        raise QuizStateError("passing_percentage must be between 0 and 100.")
    quiz.passing_score = round(total_points * float(quiz.passing_percentage) / 100, 2)
    quiz.status = APPROVED_STATUS
    quiz.approved_by_id = approver.id
    quiz.approved_at = datetime.now(UTC)
    db.commit()
    db.refresh(quiz)
    return quiz


def reopen(db: Session, quiz: Quiz) -> Quiz:
    if quiz.status != APPROVED_STATUS:
        raise QuizStateError("Only an approved quiz can be reopened.")
    quiz.status = EDITABLE_STATUS
    quiz.approved_by_id = None
    quiz.approved_at = None
    db.commit()
    db.refresh(quiz)
    return quiz


def delete_quiz(db: Session, quiz: Quiz) -> None:
    if quiz.status != EDITABLE_STATUS:
        raise QuizStateError("Only a draft quiz can be deleted.")
    db.delete(quiz)
    db.commit()


def require_exportable(quiz: Quiz) -> None:
    if quiz.status != APPROVED_STATUS:
        raise QuizStateError("Approve this quiz before exporting it.")
