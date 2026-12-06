"""Shared quiz-skill evaluation for the result radar and the profile (AI-205).

The radar on the result screen and the persisted student profile must agree on
which Dreyfus level a quiz attempt earned. Both call
:func:`evaluate_quiz_skill_levels`, which groups questions by the real
``skill_id`` and passes that skill's rubric thresholds to the existing
``evaluate_skill_taxonomy`` gate.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.quiz import SKILL_LEVELS, Quiz
from app.models.skill import SkillLevelRubric
from app.services.skill_taxonomy_service import (
    DEFAULT_ANOMALY_THRESHOLD,
    DEFAULT_MIN_SAMPLE_SIZE,
    DEFAULT_THRESHOLDS,
    LEVEL_NORMALIZATION,
    evaluate_skill_taxonomy,
)


def _answer_groups(
    quiz: Quiz,
    answers_by_qid: dict[uuid.UUID, Any],
) -> dict[str, dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for question in quiz.questions:
        if not question.skill_id:
            continue
        key = str(question.skill_id)
        group = groups.get(key)
        if group is None:
            skill = question.skill
            group = groups[key] = {
                "skill_id": question.skill_id,
                "skill_code": skill.code if skill else key,
                "skill_name": skill.name if skill else key,
                "answers": [],
            }
        answer = answers_by_qid.get(question.id)
        earned = Decimal(str(answer.score_awarded or 0)) if answer else Decimal(0)
        maximum = Decimal(str(question.points or 1.0))
        difficulty = (question.difficulty or "NO_EXPERIENCE").upper()
        group["answers"].append(
            {
                "difficulty": difficulty,
                "earned_pts": earned,
                "max_pts": maximum,
            }
        )
    return groups


def load_skill_thresholds(
    db: Session | None,
    skill_ids: list[uuid.UUID],
) -> dict[str, dict[str, int]]:
    """Return ``{skill_id: {canonical_level: threshold_pct}}`` for the skills.

    Rubric levels written with a legacy alias (``NOVICE``, ``BEGINNER``,
    ``COMPETENT``, ``PROFICIENT``, ``MASTER``) are normalized to the canonical
    level. An exact canonical row wins over an alias; duplicate aliases keep the
    stricter threshold so the choice is deterministic.
    """

    if db is None or not skill_ids:
        return {}
    rows = (
        db.execute(
            select(SkillLevelRubric).where(SkillLevelRubric.skill_id.in_(skill_ids))
        )
        .scalars()
        .all()
    )
    thresholds: dict[str, dict[str, int]] = {}
    exact_levels: dict[str, set[str]] = {}
    for row in rows:
        if row.threshold_pct is None:
            continue
        raw_level = (row.level or "").strip().upper()
        canonical = LEVEL_NORMALIZATION.get(raw_level, raw_level)
        if canonical not in SKILL_LEVELS:
            continue
        key = str(row.skill_id)
        bucket = thresholds.setdefault(key, {})
        exact = exact_levels.setdefault(key, set())
        threshold = int(row.threshold_pct)
        is_exact = raw_level == canonical
        if canonical not in bucket:
            bucket[canonical] = threshold
            if is_exact:
                exact.add(canonical)
        elif is_exact:
            bucket[canonical] = threshold
            exact.add(canonical)
        elif canonical not in exact:
            bucket[canonical] = max(bucket[canonical], threshold)
    return thresholds


def evaluate_quiz_skill_levels(
    db: Session | None,
    quiz: Quiz,
    answers_by_qid: dict[uuid.UUID, Any],
    *,
    anomaly_threshold: int = DEFAULT_ANOMALY_THRESHOLD,
    min_sample_size: int = DEFAULT_MIN_SAMPLE_SIZE,
) -> dict[str, dict[str, Any]]:
    """Evaluate every skill in the quiz, keyed by ``str(skill_id)``.

    The gating policy is exactly ``evaluate_skill_taxonomy``; only the
    thresholds become per-skill (rubric override, defaults for missing levels).
    """

    groups = _answer_groups(quiz, answers_by_qid)
    if not groups:
        return {}

    skill_ids: list[uuid.UUID] = []
    for key in groups:
        try:
            skill_ids.append(uuid.UUID(key))
        except ValueError:
            continue
    thresholds_by_skill = load_skill_thresholds(db, skill_ids)

    results: dict[str, dict[str, Any]] = {}
    for key, group in groups.items():
        thresholds = dict(DEFAULT_THRESHOLDS)
        thresholds.update(thresholds_by_skill.get(key, {}))
        evaluated = evaluate_skill_taxonomy(
            {group["skill_code"]: group},
            thresholds=thresholds,
            anomaly_threshold=anomaly_threshold,
            min_sample_size=min_sample_size,
        )
        result = evaluated["skills"][group["skill_code"]]
        result["skill_id"] = key
        result["skill_code"] = group["skill_code"]
        result["skill_name"] = group["skill_name"]
        results[key] = result
    return results
