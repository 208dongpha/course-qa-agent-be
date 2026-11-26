"""Blueprint sampling and intelligent quiz generation service (AI-149 / AI-151).

Implements standardized blueprint matrix sampling from Question Bank with
on-demand document generation fallback and per-question regeneration.
"""

from __future__ import annotations

import logging
import random
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session, selectinload

from app.models.course import Class
from app.models.question_bank import BankQuestion
from app.models.quiz import Quiz, QuizOption, QuizQuestion
from app.models.skill import Skill
from app.models.user import User
from app.schemas.question_bank import DocumentQuestionGenRequest
from app.schemas.quiz import (
    BlueprintAvailabilityResponse,
    BlueprintCellAvailability,
    BlueprintSkillCell,
    QuizGenerateBlueprintRequest,
    QuizOptionCreate,
    QuizQuestionCreate,
    SkillMasteryLevelBreakdown,
    SkillMasteryRadarItem,
)
from app.services import question_bank_service, quiz_generation_service
from app.services.quiz_excel import FILL_IN_BLANK_ANSWERS_KEY
from app.services.quiz_validation import (
    MAX_REGENERATION_ATTEMPTS,
    GeneratedQuestion,
    ValidationSpec,
    validate_batch,
)
from app.services.skill_evaluation import evaluate_quiz_skill_levels

logger = logging.getLogger(__name__)

EQUIVALENT_DIFFICULTIES: dict[str, set[str]] = {
    "REMEMBER": {"REMEMBER", "NOVICE", "NO_EXPERIENCE"},
    "NO_EXPERIENCE": {"REMEMBER", "NOVICE", "NO_EXPERIENCE"},
    "NOVICE": {"REMEMBER", "NOVICE", "NO_EXPERIENCE"},
    "UNDERSTAND": {"UNDERSTAND", "BEGINNER", "BASIC"},
    "BASIC": {"UNDERSTAND", "BEGINNER", "BASIC"},
    "BEGINNER": {"UNDERSTAND", "BEGINNER", "BASIC"},
    "APPLY": {"APPLY", "COMPETENT", "INTERMEDIATE"},
    "INTERMEDIATE": {"APPLY", "COMPETENT", "INTERMEDIATE"},
    "COMPETENT": {"APPLY", "COMPETENT", "INTERMEDIATE"},
    "ANALYZE": {"ANALYZE", "PROFICIENT", "ADVANCED", "MASTER", "EXPERT"},
    "ADVANCED": {"ANALYZE", "PROFICIENT", "ADVANCED"},
    "PROFICIENT": {"ANALYZE", "PROFICIENT", "ADVANCED"},
    "EXPERT": {"EXPERT", "MASTER", "ANALYZE"},
    "MASTER": {"EXPERT", "MASTER", "ANALYZE"},
}

BLOOM_TAXONOMY_LEVELS = ("REMEMBER", "UNDERSTAND", "APPLY", "ANALYZE")


def get_blueprint_availability(db: Session, class_id: uuid.UUID) -> BlueprintAvailabilityResponse:
    """Return Question Bank question counts mapped across class skills and Dreyfus tiers."""
    clazz = db.scalar(select(Class).where(Class.id == class_id))
    if not clazz:
        raise ValueError("Class not found.")

    skills = list(
        db.scalars(
            select(Skill)
            .where(Skill.class_id == class_id)
            .order_by(Skill.code.asc())
        ).all()
    )

    # Count bank questions grouped by (skill_id, difficulty)
    counts_query = (
        select(
            BankQuestion.skill_id,
            BankQuestion.difficulty,
            func.count(BankQuestion.id).label("count"),
        )
        .where(
            BankQuestion.class_id == class_id,
            BankQuestion.skill_id.is_not(None),
        )
        .group_by(BankQuestion.skill_id, BankQuestion.difficulty)
    )
    counts_rows = db.execute(counts_query).all()
    raw_counts: dict[tuple[uuid.UUID, str], int] = {}
    for skill_id, difficulty, count in counts_rows:
        raw_counts[(skill_id, str(difficulty).upper())] = count

    levels_to_report = [
        "NO_EXPERIENCE",
        "BASIC",
        "INTERMEDIATE",
        "ADVANCED",
        "EXPERT",
    ]

    cells: list[BlueprintCellAvailability] = []
    for skill in skills:
        for lvl in levels_to_report:
            equiv = EQUIVALENT_DIFFICULTIES.get(lvl, {lvl})
            c = sum(raw_counts.get((skill.id, d.upper()), 0) for d in equiv)
            cells.append(
                BlueprintCellAvailability(
                    skill_id=skill.id,
                    skill_code=skill.code,
                    skill_name=skill.name,
                    difficulty=lvl,
                    available_in_bank=c,
                )
            )

    total_bank = db.scalar(
        select(func.count(BankQuestion.id)).where(BankQuestion.class_id == class_id)
    ) or 0

    type_counts_query = (
        select(
            BankQuestion.question_type,
            func.count(BankQuestion.id),
        )
        .where(BankQuestion.class_id == class_id)
        .group_by(BankQuestion.question_type)
    )
    type_counts_rows = db.execute(type_counts_query).all()
    bank_type_counts = {str(t).upper(): count for t, count in type_counts_rows if t}

    return BlueprintAvailabilityResponse(
        class_id=class_id,
        cells=cells,
        total_bank_questions=total_bank,
        bank_type_counts=bank_type_counts,
    )


@dataclass
class _ValidatedQuestion:
    """A validated question payload bound to the blueprint cell it fills."""

    payload: QuizQuestionCreate
    skill_id: uuid.UUID
    difficulty: str
    confidence: float | None = None
    flags: list[str] = field(default_factory=list)


def _bank_question_payload(bank_question: Any) -> dict[str, Any]:
    """Build a validator payload for a bank/generated row, relabelling options A-F."""

    question_type = str(
        getattr(bank_question, "question_type", "") or "SINGLE_CHOICE"
    ).upper()
    labels = ["A", "B", "C", "D", "E", "F"]
    options: list[dict[str, Any]] = []
    if question_type in ("SINGLE_CHOICE", "MULTIPLE_CHOICE"):
        for index, option in enumerate(list(getattr(bank_question, "options", None) or [])):
            label = labels[index] if index < len(labels) else f"Opt{index + 1}"
            options.append(
                {
                    "option_label": label,
                    "option_text": getattr(option, "option_text", ""),
                    "is_correct": bool(getattr(option, "is_correct", False)),
                }
            )
        if question_type == "MULTIPLE_CHOICE":
            correct_count = sum(1 for opt in options if opt["is_correct"])
            if correct_count <= 1:
                question_type = "SINGLE_CHOICE"

    grading_config = getattr(bank_question, "grading_config", None)
    correct_answers: list[str] = []
    if question_type == "FILL_IN_BLANK" and isinstance(grading_config, dict):
        raw_answers = grading_config.get(FILL_IN_BLANK_ANSWERS_KEY)
        if isinstance(raw_answers, list):
            correct_answers = [str(answer) for answer in raw_answers]
        elif isinstance(raw_answers, str):
            correct_answers = [raw_answers]

    points = getattr(bank_question, "points", None)
    if not isinstance(points, (int, float)) or points <= 0:
        points = 1.0

    return {
        "question_type": question_type,
        "question": getattr(bank_question, "question", "") or "",
        "points": points,
        "difficulty": str(getattr(bank_question, "difficulty", "") or "NOVICE").upper(),
        "explanation": getattr(bank_question, "explanation", None),
        "rubric": getattr(bank_question, "rubric", None),
        "source_reference": getattr(bank_question, "source_reference", None),
        "grading_config": grading_config,
        "options": options,
        "correct_answers": correct_answers,
    }


def _candidate_from_bank(bank_question: Any) -> tuple[GeneratedQuestion, list[str]]:
    """Wrap a bank/generated row as a validator candidate plus its source flags."""

    source_flags = getattr(bank_question, "validation_flags", None) or []
    if not source_flags:
        # BankQuestion has no validation_flags column; AI-206 stores the cue
        # flags inside grading_config, so read them from there.
        grading_config = getattr(bank_question, "grading_config", None)
        if isinstance(grading_config, dict):
            source_flags = grading_config.get("validation_flags") or []
    return (
        GeneratedQuestion(
            data=_bank_question_payload(bank_question),
            confidence=getattr(bank_question, "confidence", None),
        ),
        [str(flag) for flag in source_flags],
    )


def _matches_cell(bank_question: Any, *, class_id: uuid.UUID, cell: BlueprintSkillCell) -> bool:
    """Return whether a generated row belongs to the requested blueprint cell."""

    if str(getattr(bank_question, "class_id", None) or "") != str(class_id):
        return False
    if str(getattr(bank_question, "skill_id", None) or "") != str(cell.skill_id):
        return False
    difficulty = str(getattr(bank_question, "difficulty", "") or "").upper()
    cell_diff = str(cell.difficulty).upper()
    equiv = EQUIVALENT_DIFFICULTIES.get(cell_diff, {cell_diff})
    return difficulty in equiv or difficulty == cell_diff


DREYFUS_LADDER_ORDER = (
    "NO_EXPERIENCE",
    "BASIC",
    "INTERMEDIATE",
    "ADVANCED",
    "EXPERT",
)

BLOOM_LADDER_WEIGHTS: dict[str, list[tuple[str, float]]] = {
    "NO_EXPERIENCE": [("NO_EXPERIENCE", 1.0)],
    "BASIC": [("NO_EXPERIENCE", 0.4), ("BASIC", 0.6)],
    "INTERMEDIATE": [("NO_EXPERIENCE", 0.20), ("BASIC", 0.30), ("INTERMEDIATE", 0.50)],
    "ADVANCED": [("NO_EXPERIENCE", 0.15), ("BASIC", 0.25), ("INTERMEDIATE", 0.30), ("ADVANCED", 0.30)],
    "EXPERT": [("NO_EXPERIENCE", 0.10), ("BASIC", 0.20), ("INTERMEDIATE", 0.25), ("ADVANCED", 0.25), ("EXPERT", 0.20)],
}


def _collect_cell_questions(
    db: Session,
    *,
    class_id: uuid.UUID,
    cell: BlueprintSkillCell,
    available: Sequence[BankQuestion],
    accepted: Sequence[_ValidatedQuestion],
    req: QuizGenerateBlueprintRequest,
    user_id: uuid.UUID,
    bank_limit: int | None = None,
) -> list[_ValidatedQuestion]:
    """Validate the bank pool for one cell and refill missing slots with bounded generation."""

    needed = cell.count
    difficulty = str(cell.difficulty).upper()
    cell_questions: list[_ValidatedQuestion] = []

    def validate(
        candidates: list[tuple[GeneratedQuestion, list[str]]],
        limit: int,
        relax_type_quota: bool = False,
    ) -> None:
        if not candidates or len(cell_questions) >= needed:
            return
        cap = min(needed, len(cell_questions) + limit)
        # No total_questions cap: validate_batch would count a candidate as accepted
        # before the type quota below can hold it back, then reject the rest of the
        # batch as COUNT_EXCEEDED and leave the cell empty. The loop stops at `cap`.
        spec = ValidationSpec()
        existing = [item.payload for item in accepted] + [
            item.payload for item in cell_questions
        ]
        result = validate_batch(
            [candidate for candidate, _ in candidates],
            spec,
            existing=existing,
        )
        held_back: list[tuple[object, list[str], object]] = []
        for outcome, (_, source_flags) in zip(result.results, candidates, strict=True):
            if len(cell_questions) >= cap:
                break
            if not outcome.accepted or outcome.question is None:
                logger.info(
                    "Cell (skill=%s, diff=%s) rejected candidate %d: %s",
                    cell.skill_id,
                    difficulty,
                    outcome.index,
                    "; ".join(
                        f"{issue.code}: {issue.message}" for issue in outcome.issues
                    )
                    or "no issues reported",
                )
                continue
            flags = list(dict.fromkeys([*source_flags, *outcome.flags]))
            if req.type_distribution and not relax_type_quota and req.auto_generate_missing:
                qtype = str(getattr(outcome.question, "question_type", "") or "").upper()
                target_quota = req.type_distribution.get(qtype, 0)
                curr_count = sum(
                    1
                    for q in list(accepted) + list(cell_questions)
                    if str(getattr(q.payload, "question_type", "") or "").upper() == qtype
                )
                if curr_count >= target_quota:
                    logger.info(
                        "Cell (skill=%s, diff=%s) held back candidate %d: type %s already at quota %d",
                        cell.skill_id,
                        difficulty,
                        outcome.index,
                        qtype,
                        target_quota,
                    )
                    held_back.append((outcome.question, flags, outcome.confidence))
                    continue
            cell_questions.append(
                _ValidatedQuestion(
                    payload=outcome.question,
                    skill_id=cell.skill_id,
                    difficulty=difficulty,
                    confidence=outcome.confidence,
                    flags=flags,
                )
            )
        # The type mix is a soft target. If the model only produced the type that is
        # already at quota, fill the cell with those instead of failing it.
        for question, flags, confidence in held_back:
            if len(cell_questions) >= cap:
                break
            cell_questions.append(
                _ValidatedQuestion(
                    payload=question,
                    skill_id=cell.skill_id,
                    difficulty=difficulty,
                    confidence=confidence,
                    flags=flags,
                )
            )

    # 80/20 Rule: limit initial bank intake to bank_limit if specified
    bank_take = needed if bank_limit is None else min(needed, max(0, bank_limit))
    validate([_candidate_from_bank(bank_question) for bank_question in available], bank_take)

    attempts = 0
    while (
        req.auto_generate_missing
        and len(cell_questions) < needed
        and attempts < MAX_REGENERATION_ATTEMPTS
    ):
        attempts += 1
        missing = needed - len(cell_questions)
        logger.info(
            "Cell (skill=%s, diff=%s) still lacks %d valid questions; generation attempt %d/%d.",
            cell.skill_id,
            difficulty,
            missing,
            attempts,
            MAX_REGENERATION_ATTEMPTS,
        )
        needed_types = []
        if req.type_distribution:
            pool = list(accepted) + list(cell_questions)
            counts = {
                qtype.upper(): sum(
                    1
                    for q in pool
                    if str(getattr(q.payload, "question_type", "") or "").upper()
                    == qtype.upper()
                )
                for qtype in req.type_distribution
            }
            needed_types = [
                qtype
                for qtype, target in req.type_distribution.items()
                if counts.get(qtype.upper(), 0) < target
            ]
            # Every type is already at its quiz-wide target, but this cell still has
            # empty slots. Ask for the requested types rather than nothing.
            if not needed_types:
                needed_types = list(req.type_distribution)
        if not needed_types and req.question_types:
            needed_types = list(req.question_types)
        if not needed_types:
            needed_types = ["SINGLE_CHOICE"]

        try:
            generated = question_bank_service.generate_questions_from_documents(
                db=db,
                class_id=class_id,
                req=DocumentQuestionGenRequest(
                    document_ids=[str(document_id) for document_id in req.document_ids],
                    skill_ids=[str(cell.skill_id)],
                    question_types=needed_types,
                    difficulty_levels=[cell.difficulty],
                    questions_per_level={difficulty: missing},
                    num_questions=missing,
                ),
                user_id=user_id,
            )
        except Exception as exc:  # noqa: BLE001 - generator boundary
            logger.warning("On-demand fallback generation failed: %s", exc)
            continue

        candidates = [
            _candidate_from_bank(bank_question)
            for bank_question in (generated or [])
            if _matches_cell(bank_question, class_id=class_id, cell=cell)
        ]
        dropped = len(generated or []) - len(candidates)
        if dropped:
            logger.info(
                "Cell (skill=%s, diff=%s) dropped %d generated rows that did not match the cell "
                "(class/skill/difficulty mismatch).",
                cell.skill_id,
                difficulty,
                dropped,
            )
        validate(candidates, missing)

    if len(cell_questions) < needed:
        # Re-query all bank questions (including freshly generated ones) for this cell
        equiv = EQUIVALENT_DIFFICULTIES.get(difficulty, {difficulty})
        fresh_stmt = select(BankQuestion).where(
            BankQuestion.class_id == class_id,
            BankQuestion.skill_id == cell.skill_id,
            func.upper(BankQuestion.difficulty).in_([d.upper() for d in equiv]),
        )
        if req.question_types:
            fresh_stmt = fresh_stmt.where(BankQuestion.question_type.in_(req.question_types))
        fresh_available = list(db.scalars(fresh_stmt).all())

        validate(
            [_candidate_from_bank(bank_question) for bank_question in fresh_available],
            needed - len(cell_questions),
            relax_type_quota=True,
        )

    # If still missing and question_types was filtered, relax question_types filter to prevent failure
    if len(cell_questions) < needed:
        fresh_stmt_all_types = select(BankQuestion).where(
            BankQuestion.class_id == class_id,
            BankQuestion.skill_id == cell.skill_id,
            func.upper(BankQuestion.difficulty).in_([d.upper() for d in equiv]),
        )
        all_types_available = list(db.scalars(fresh_stmt_all_types).all())
        validate(
            [_candidate_from_bank(bank_question) for bank_question in all_types_available],
            needed - len(cell_questions),
            relax_type_quota=True,
        )

    if len(cell_questions) < needed:
        raise ValueError(
            f"Insufficient valid questions for skill {cell.skill_id} at {difficulty}: "
            f"required {needed}, validated {len(cell_questions)}."
        )
    return cell_questions


def _persist_blueprint_quiz(
    db: Session,
    *,
    class_id: uuid.UUID,
    req: QuizGenerateBlueprintRequest,
    user_id: uuid.UUID,
    questions: Sequence[_ValidatedQuestion],
) -> Quiz:
    """Create the quiz and its questions only after every cell passed validation."""

    labels = ["A", "B", "C", "D", "E", "F"]
    quiz = Quiz(
        class_id=class_id,
        creator_id=user_id,
        title=req.title,
        description=req.description,
        time_limit_minutes=req.time_limit_minutes if req.time_limit_minutes is not None else 45,
        passing_score=req.passing_score,
        passing_percentage=req.passing_percentage if getattr(req, "passing_percentage", None) is not None else 70.0,
        opens_at=req.opens_at,
        closes_at=req.closes_at,
        max_attempts=req.max_attempts if req.max_attempts is not None else 1,
        show_solutions_after_submission=req.show_solutions_after_submission,
        status="DRAFT",
    )

    try:
        db.add(quiz)
        db.flush()

        for index, draft in enumerate(questions):
            payload = draft.payload
            q_type = str(payload.question_type).upper()
            if q_type == "MULTIPLE_CHOICE":
                correct_count = sum(
                    1 for opt in list(payload.options) if getattr(opt, "is_correct", False)
                )
                if correct_count <= 1:
                    q_type = "SINGLE_CHOICE"
            question = QuizQuestion(
                quiz_id=quiz.id,
                skill_id=draft.skill_id,
                question_type=q_type,
                question=payload.question,
                points=payload.points,
                difficulty=draft.difficulty,
                order_index=index,
                explanation=payload.explanation,
                rubric=payload.rubric,
                source_reference=payload.source_reference,
                grading_config=dict(payload.grading_config) if payload.grading_config else None,
                confidence=draft.confidence,
                validation_flags=list(draft.flags) or None,
            )
            db.add(question)
            db.flush()

            options = list(payload.options)
            if req.shuffle_options and payload.question_type in (
                "SINGLE_CHOICE",
                "MULTIPLE_CHOICE",
            ):
                random.shuffle(options)

            for option_index, option in enumerate(options):
                label = (
                    labels[option_index]
                    if option_index < len(labels)
                    else f"Opt{option_index + 1}"
                )
                db.add(
                    QuizOption(
                        question_id=question.id,
                        option_label=label,
                        option_text=option.option_text,
                        is_correct=option.is_correct,
                        order_index=option_index,
                    )
                )

        db.commit()
    except Exception:
        db.rollback()
        raise

    db.refresh(quiz)
    return quiz


def generate_quiz_from_blueprint(
    db: Session,
    class_id: uuid.UUID,
    req: QuizGenerateBlueprintRequest,
    user_id: uuid.UUID,
) -> Quiz:
    """Sample and validate questions from the Question Bank using a blueprint matrix.

    Every candidate passes the shared AI-150 validator before the quiz is created:
    malformed bank rows, duplicate option text and exact/near duplicate questions
    (also across blueprint cells) never reach the draft. Missing slots are refilled
    from the same cell with bounded AI-149 document generation when enabled.
    """
    clazz = db.scalar(select(Class).where(Class.id == class_id))
    if not clazz:
        raise ValueError("Class not found.")

    # 1. Resolve requested blueprint distribution cells
    cells_to_sample: list[BlueprintSkillCell] = []
    if req.custom_distribution:
        cells_to_sample = list(req.custom_distribution)
    elif req.target_skill_level is not None:
        raw_level = req.target_skill_level
        target_level_str = "INTERMEDIATE"
        if isinstance(raw_level, int) and 0 <= raw_level < len(DREYFUS_LADDER_ORDER):
            target_level_str = DREYFUS_LADDER_ORDER[raw_level]
        elif isinstance(raw_level, str):
            clean = raw_level.strip().upper()
            target_level_str = clean if clean in BLOOM_LADDER_WEIGHTS else "INTERMEDIATE"

        weights = BLOOM_LADDER_WEIGHTS.get(target_level_str, BLOOM_LADDER_WEIGHTS["INTERMEDIATE"])
        num_skills = max(1, len(req.target_skill_ids))
        total_q = max(num_skills, req.questions_per_level * num_skills)
        for lvl, weight in weights:
            lvl_count = max(1, round(total_q * weight))
            q_per_skill = max(1, lvl_count // num_skills)
            for skill_id in req.target_skill_ids:
                cells_to_sample.append(
                    BlueprintSkillCell(
                        skill_id=skill_id,
                        difficulty=lvl,
                        count=q_per_skill,
                    )
                )
    else:
        for skill_id in req.target_skill_ids:
            for lvl in req.target_levels:
                cells_to_sample.append(
                    BlueprintSkillCell(
                        skill_id=skill_id,
                        difficulty=lvl,
                        count=req.questions_per_level,
                    )
                )

    if not cells_to_sample:
        raise ValueError("No blueprint cells specified for quiz generation.")

    # Compute 80/20 bank quota per cell (80% from bank, 20% fresh AI generated)
    total_requested = sum(c.count for c in cells_to_sample)

    # If question types are selected without explicit per-type counts, auto-distribute using realistic exam weights (65% Single, 20% Multi, 15% Fill)
    if not req.type_distribution and req.question_types:
        base_weights = {
            "SINGLE_CHOICE": 0.65,
            "MULTIPLE_CHOICE": 0.20,
            "FILL_IN_BLANK": 0.15,
        }
        active_types = [str(qt).upper() for qt in req.question_types]
        total_w = sum(base_weights.get(qt, 1.0 / len(active_types)) for qt in active_types) or 1.0

        raw_dist = []
        for qt in active_types:
            norm_w = base_weights.get(qt, 1.0 / len(active_types)) / total_w
            exact = total_requested * norm_w
            fl = int(exact)
            rem = exact - fl
            raw_dist.append({"type": qt, "floor": fl, "remainder": rem})

        allocated = sum(item["floor"] for item in raw_dist)
        missing = total_requested - allocated
        diffs = sorted(raw_dist, key=lambda x: x["remainder"], reverse=True)
        bonus_types = {diffs[i]["type"] for i in range(min(max(0, missing), len(diffs)))}

        req.type_distribution = {
            item["type"]: item["floor"] + (1 if item["type"] in bonus_types else 0)
            for item in raw_dist
        }

    cell_bank_limits: list[int] = []
    if not req.auto_generate_missing:
        cell_bank_limits = [c.count for c in cells_to_sample]
    else:
        global_bank_quota = round(total_requested * 0.8)
        raw = [c.count * 0.8 for c in cells_to_sample]
        floored = [int(r) for r in raw]
        rem = global_bank_quota - sum(floored)
        diffs = sorted(range(len(raw)), key=lambda i: raw[i] - floored[i], reverse=True)
        for i in range(min(max(0, rem), len(diffs))):
            floored[diffs[i]] += 1
        cell_bank_limits = floored

    chosen_questions: list[_ValidatedQuestion] = []

    # 2. Validate each cell's bank pool and fill shortfalls from the same cell
    for idx, cell in enumerate(cells_to_sample):
        difficulty = str(cell.difficulty).upper()
        equiv = EQUIVALENT_DIFFICULTIES.get(difficulty, {difficulty})
        bank_query = (
            select(BankQuestion)
            .options(selectinload(BankQuestion.options))
            .where(
                BankQuestion.class_id == class_id,
                BankQuestion.skill_id == cell.skill_id,
                func.upper(BankQuestion.difficulty).in_([d.upper() for d in equiv]),
            )
        )
        if req.question_types:
            bank_query = bank_query.where(BankQuestion.question_type.in_(req.question_types))

        available = list(db.scalars(bank_query).all())
        random.shuffle(available)

        if req.type_distribution:
            def type_priority(bq: BankQuestion) -> int:
                qtype = str(getattr(bq, "question_type", "") or "").upper()
                target_quota = req.type_distribution.get(qtype, 0)
                already_chosen = sum(
                    1 for q in chosen_questions
                    if str(getattr(q.payload, "question_type", "") or "").upper() == qtype
                )
                return 0 if already_chosen < target_quota else 1

            available.sort(key=type_priority)
        chosen_questions.extend(
            _collect_cell_questions(
                db,
                class_id=class_id,
                cell=cell,
                available=available,
                accepted=chosen_questions,
                req=req,
                user_id=user_id,
                bank_limit=cell_bank_limits[idx] if idx < len(cell_bank_limits) else None,
            )
        )

    if not chosen_questions:
        raise ValueError("Could not assemble any questions for the requested blueprint.")

    # 3. Apply question-level shuffle if requested
    if req.shuffle_questions:
        random.shuffle(chosen_questions)

    # 4. Create the quiz only after validation has accepted every requested slot
    return _persist_blueprint_quiz(
        db,
        class_id=class_id,
        req=req,
        user_id=user_id,
        questions=chosen_questions,
    )


def swap_or_regenerate_question(
    *,
    db: Session,
    question: QuizQuestion,
    instructions: str | None = None,
    requested_by: User,
) -> QuizQuestionCreate:
    """Swap an individual quiz question with a matching alternative from Bank or generate fresh."""
    quiz = db.scalar(select(Quiz).where(Quiz.id == question.quiz_id))
    if not quiz:
        raise ValueError("Quiz not found.")

    class_id = quiz.class_id
    existing_q_texts = {
        q.question.strip().lower()
        for q in db.scalars(select(QuizQuestion).where(QuizQuestion.quiz_id == quiz.id)).all()
    }

    # Find another question in Question Bank with identical skill and difficulty
    equiv = EQUIVALENT_DIFFICULTIES.get(question.difficulty.upper(), {question.difficulty.upper()})
    bank_query = (
        select(BankQuestion)
        .options(selectinload(BankQuestion.options))
        .where(
            BankQuestion.class_id == class_id,
            func.upper(BankQuestion.difficulty).in_([d.upper() for d in equiv]),
        )
    )
    if question.skill_id:
        bank_query = bank_query.where(BankQuestion.skill_id == question.skill_id)

    candidates = [
        bq
        for bq in db.scalars(bank_query).all()
        if bq.question.strip().lower() not in existing_q_texts
    ]

    labels = ["A", "B", "C", "D", "E", "F"]
    if candidates:
        chosen = random.choice(candidates)
        options_create: list[QuizOptionCreate] = []
        for idx, opt in enumerate(chosen.options or []):
            label = labels[idx] if idx < len(labels) else f"Opt{idx + 1}"
            options_create.append(
                QuizOptionCreate(
                    option_label=label,
                    option_text=opt.option_text,
                    is_correct=opt.is_correct,
                )
            )
        return QuizQuestionCreate(
            question_type=chosen.question_type or question.question_type,
            question=chosen.question,
            points=question.points,
            difficulty=chosen.difficulty or question.difficulty,
            skill_id=chosen.skill_id or question.skill_id,
            explanation=chosen.explanation,
            rubric=chosen.rubric,
            source_reference=chosen.source_reference,
            options=options_create,
        )

    # Fallback: on-demand generate a single replacement question from class documents
    generated = question_bank_service.generate_questions_from_documents(
        db=db,
        class_id=class_id,
        req=DocumentQuestionGenRequest(
            document_ids=[],
            skill_ids=[str(question.skill_id)] if question.skill_id else [],
            question_types=[question.question_type],
            difficulty_levels=[question.difficulty],
            questions_per_level={question.difficulty: 1},
            num_questions=1,
        ),
        user_id=requested_by.id,
    )
    if not generated:
        raise ValueError("No replacement question could be found or generated.")

    fresh = generated[0]
    options_create: list[QuizOptionCreate] = []
    for idx, opt in enumerate(fresh.options or []):
        label = labels[idx] if idx < len(labels) else f"Opt{idx + 1}"
        options_create.append(
            QuizOptionCreate(
                option_label=label,
                option_text=opt.option_text,
                is_correct=opt.is_correct,
            )
        )

    return QuizQuestionCreate(
        question_type=fresh.question_type or question.question_type,
        question=fresh.question,
        points=question.points,
        difficulty=fresh.difficulty or question.difficulty,
        skill_id=fresh.skill_id or question.skill_id,
        explanation=fresh.explanation,
        rubric=fresh.rubric,
        source_reference=fresh.source_reference,
        options=options_create,
    )


def compute_skill_radar_report(
    quiz: Quiz,
    answers_by_qid: dict[uuid.UUID, Any],
    *,
    session: Session | None = None,
) -> list[SkillMasteryRadarItem]:
    """Compute the Dreyfus radar with the same evaluation the profile persists.

    ``session`` defaults to the quiz's own session so rubric thresholds are
    loaded from the database; callers may pass it explicitly when the quiz was
    loaded elsewhere. ``evaluate_quiz_skill_levels`` is the single source of
    truth shared with the AI-205 attainment writer.
    """
    db = session if session is not None else object_session(quiz)
    evaluated = evaluate_quiz_skill_levels(db, quiz, answers_by_qid)
    radar_items: list[SkillMasteryRadarItem] = []

    for res in evaluated.values():
        breakdown_dict = {}
        for lvl, b in res.get("level_breakdown", {}).items():
            breakdown_dict[lvl] = SkillMasteryLevelBreakdown(
                count=b.get("count", 0),
                earned=b.get("earned", 0.0),
                max=b.get("max", 0.0),
                rate=b.get("rate"),
                passed=b.get("passed", False),
                threshold=b.get("threshold", 70),
                status=b.get("status", "NO_DATA"),
            )
        gaps = []
        if res.get("has_foundation_gap"):
            gaps.append(
                f"Foundation gap detected: passed higher levels but blocked at {res.get('blocked_at')}."
            )
        radar_items.append(
            SkillMasteryRadarItem(
                skill_id=str(res.get("skill_id", "")),
                skill_code=res.get("skill_code", ""),
                skill_name=res.get("skill_name", res.get("skill_code", "")),
                achieved_level=res.get("achieved_level", "NONE"),
                ceiling_level=res.get("ceiling_level"),
                percentage=res.get("radar_value", 0.0),
                is_blocked=res.get("blocked_at") is not None,
                blocked_at=res.get("blocked_at"),
                reason=res.get("reason"),
                foundation_gaps=gaps,
                breakdown=breakdown_dict,
            )
        )

    return radar_items


# Install our swap_or_regenerate_question handler into quiz_generation_service
quiz_generation_service.set_regenerator(swap_or_regenerate_question)
