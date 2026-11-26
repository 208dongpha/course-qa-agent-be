"""AI-205: grading writes the highest attained skill level, shared with the radar."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import models  # noqa: F401
from app.core.database import Base
from app.models.course import Class
from app.models.quiz import Quiz, QuizAnswer, QuizAttempt, QuizOption, QuizQuestion
from app.models.skill import (
    ClassSkill,
    Skill,
    SkillLevelRubric,
    StudentSkillAttainment,
)
from app.models.user import Role, User
from app.services import skill_attainment_service
from app.services.quiz_attempt_service import (
    _ensure_graded,
    _finalize,
    grade_attempt,
)
from app.services.quiz_generator_service import compute_skill_radar_report


@pytest.fixture()
def db_session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _user(db: Session, role_name: str, email: str, full_name: str) -> User:
    role = db.query(Role).filter_by(name=role_name).first()
    if role is None:
        role = Role(name=role_name)
        db.add(role)
        db.flush()
    user = User(
        id=uuid.uuid4(),
        full_name=full_name,
        email=email,
        role_id=role.id,
        status="ACTIVE",
    )
    db.add(user)
    db.flush()
    return user


def _class(db: Session) -> tuple[User, User, Class]:
    trainer = _user(db, "TRAINER", "trainer@example.com", "Trainer")
    student = _user(db, "STUDENT", "student@example.com", "Student")
    clazz = Class(
        id=uuid.uuid4(),
        trainer_id=trainer.id,
        code="AI205-A",
        name="AI-205 Class",
        credits=3,
        semester="HK1",
        academic_year="2026-2027",
        status="ACTIVE",
    )
    db.add(clazz)
    db.flush()
    return trainer, student, clazz


def _skill(
    db: Session, clazz: Class, code: str, *, skill_id: uuid.UUID | None = None
) -> Skill:
    skill = Skill(
        id=skill_id or uuid.uuid4(),
        class_id=clazz.id,
        code=code,
        name=code.replace("_", " ").title(),
        category="PROGRAMMING",
    )
    db.add(skill)
    db.flush()
    return skill


def _rubric(db: Session, skill: Skill, level: str, threshold_pct: int) -> None:
    db.add(
        SkillLevelRubric(
            id=uuid.uuid4(),
            skill_id=skill.id,
            level=level,
            threshold_pct=threshold_pct,
            description=f"{skill.code} {level}",
        )
    )
    db.flush()


def _quiz(
    db: Session,
    clazz: Class,
    trainer: User,
    *,
    passing_percentage: float = 50.0,
    time_limit_minutes: int | None = 45,
) -> Quiz:
    quiz = Quiz(
        id=uuid.uuid4(),
        class_id=clazz.id,
        creator_id=trainer.id,
        title="AI-205 Quiz",
        passing_percentage=passing_percentage,
        time_limit_minutes=time_limit_minutes,
        status="PUBLISHED",
    )
    db.add(quiz)
    db.flush()
    return quiz


def _question(db: Session, quiz: Quiz, skill: Skill | None, level: str) -> QuizQuestion:
    question = QuizQuestion(
        id=uuid.uuid4(),
        quiz_id=quiz.id,
        skill_id=skill.id if skill else None,
        question_type="SINGLE_CHOICE",
        question=f"{skill.code if skill else 'NONE'} {level} {uuid.uuid4().hex[:6]}",
        points=1.0,
        difficulty=level,
        order_index=db.query(QuizQuestion).filter(QuizQuestion.quiz_id == quiz.id).count(),
    )
    question.options = [
        QuizOption(option_label="A", option_text="right", is_correct=True, order_index=0),
        QuizOption(option_label="B", option_text="wrong", is_correct=False, order_index=1),
    ]
    db.add(question)
    db.flush()
    return question


def _questions(db: Session, quiz: Quiz, skill: Skill | None, level: str, count: int) -> None:
    for _ in range(count):
        _question(db, quiz, skill, level)


def _submit(
    db: Session,
    quiz: Quiz,
    student: User,
    correctness: list[bool],
    *,
    status: str = "SUBMITTED",
) -> QuizAttempt:
    attempt = QuizAttempt(
        id=uuid.uuid4(),
        quiz_id=quiz.id,
        student_id=student.id,
        status=status,
        submitted_at=datetime.now(UTC) if status == "SUBMITTED" else None,
    )
    db.add(attempt)
    db.flush()
    questions = sorted(quiz.questions, key=lambda q: q.order_index)
    for question, correct in zip(questions, correctness, strict=True):
        db.add(
            QuizAnswer(
                attempt_id=attempt.id,
                question_id=question.id,
                selected_option_labels=["A"] if correct else ["B"],
            )
        )
    db.commit()
    return attempt


def _rows(db: Session) -> list[StudentSkillAttainment]:
    return db.query(StudentSkillAttainment).all()


def test_attainment_written_when_skill_level_is_attained(db_session: Session) -> None:
    trainer, student, clazz = _class(db_session)
    skill = _skill(db_session, clazz, "OOP_DESIGN")
    quiz = _quiz(db_session, clazz, trainer)
    _questions(db_session, quiz, skill, "NO_EXPERIENCE", 3)
    _questions(db_session, quiz, skill, "BASIC", 3)
    attempt = _submit(db_session, quiz, student, [True] * 6)

    graded = grade_attempt(db_session, attempt.id)

    rows = _rows(db_session)
    assert len(rows) == 1
    row = rows[0]
    assert row.student_id == student.id
    assert row.skill_id == skill.id
    assert row.level == "BASIC"
    assert row.attempt_id == attempt.id
    assert row.class_id == clazz.id
    assert row.attained_at == graded.graded_at


def test_below_threshold_skill_is_not_attained(db_session: Session) -> None:
    trainer, student, clazz = _class(db_session)
    skill = _skill(db_session, clazz, "OOP_DESIGN")
    quiz = _quiz(db_session, clazz, trainer)
    _questions(db_session, quiz, skill, "NO_EXPERIENCE", 3)
    attempt = _submit(db_session, quiz, student, [True, True, False])

    grade_attempt(db_session, attempt.id)

    assert _rows(db_session) == []


def test_small_sample_still_attains(db_session: Session) -> None:
    """The blueprint spreads a fixed total across every skill x tier, so cells
    routinely hold 1-2 questions. Those must still count."""
    trainer, student, clazz = _class(db_session)
    skill = _skill(db_session, clazz, "OOP_DESIGN")
    quiz = _quiz(db_session, clazz, trainer)
    _questions(db_session, quiz, skill, "NO_EXPERIENCE", 2)
    attempt = _submit(db_session, quiz, student, [True, True])

    grade_attempt(db_session, attempt.id)

    rows = _rows(db_session)
    assert len(rows) == 1
    assert rows[0].skill_id == skill.id
    assert rows[0].level == "NO_EXPERIENCE"


def test_mixed_skills_only_attains_the_passing_skill(db_session: Session) -> None:
    trainer, student, clazz = _class(db_session)
    passing_skill = _skill(db_session, clazz, "OOP_DESIGN")
    failing_skill = _skill(db_session, clazz, "SQL_DATABASE")
    quiz = _quiz(db_session, clazz, trainer)
    _questions(db_session, quiz, passing_skill, "NO_EXPERIENCE", 3)
    _questions(db_session, quiz, failing_skill, "NO_EXPERIENCE", 3)
    attempt = _submit(db_session, quiz, student, [True] * 3 + [False] * 3)

    grade_attempt(db_session, attempt.id)

    rows = _rows(db_session)
    assert len(rows) == 1
    assert rows[0].skill_id == passing_skill.id
    assert rows[0].level == "NO_EXPERIENCE"


def test_failed_whole_quiz_can_still_attain_a_skill(db_session: Session) -> None:
    trainer, student, clazz = _class(db_session)
    passing_skill = _skill(db_session, clazz, "OOP_DESIGN")
    failing_skill = _skill(db_session, clazz, "SQL_DATABASE")
    quiz = _quiz(db_session, clazz, trainer, passing_percentage=100.0)
    _questions(db_session, quiz, passing_skill, "NO_EXPERIENCE", 3)
    _questions(db_session, quiz, failing_skill, "NO_EXPERIENCE", 3)
    attempt = _submit(db_session, quiz, student, [True] * 3 + [False] * 3)

    graded = grade_attempt(db_session, attempt.id)

    assert graded.is_passed is False
    rows = _rows(db_session)
    assert len(rows) == 1
    assert rows[0].skill_id == passing_skill.id


def test_class_skill_without_quiz_questions_is_not_attained(db_session: Session) -> None:
    trainer, student, clazz = _class(db_session)
    assessed = _skill(db_session, clazz, "OOP_DESIGN")
    unassessed = _skill(db_session, clazz, "SQL_DATABASE")
    db_session.add(
        ClassSkill(id=uuid.uuid4(), class_id=clazz.id, skill_id=unassessed.id)
    )
    db_session.commit()
    quiz = _quiz(db_session, clazz, trainer)
    _questions(db_session, quiz, assessed, "NO_EXPERIENCE", 3)
    attempt = _submit(db_session, quiz, student, [True, True, True])

    grade_attempt(db_session, attempt.id)

    rows = _rows(db_session)
    assert [row.skill_id for row in rows] == [assessed.id]


def test_rubric_thresholds_and_aliases_are_shared_with_the_radar(db_session: Session) -> None:
    trainer, student, clazz = _class(db_session)
    alias_skill = _skill(db_session, clazz, "ALIAS_SKILL")
    exact_skill = _skill(db_session, clazz, "EXACT_SKILL")
    # Legacy alias: NOVICE is the canonical NO_EXPERIENCE level.
    _rubric(db_session, alias_skill, "NOVICE", 95)
    # Canonical override: BASIC only needs 50% instead of the default 75%.
    _rubric(db_session, exact_skill, "BASIC", 50)

    quiz = _quiz(db_session, clazz, trainer)
    # 9/10 = 90%: passes the default 80%, fails the rubric's 95%.
    _questions(db_session, quiz, alias_skill, "NO_EXPERIENCE", 10)
    # 3/3 foundation + 2/3 BASIC (66.7%) passes the rubric override (50).
    _questions(db_session, quiz, exact_skill, "NO_EXPERIENCE", 3)
    _questions(db_session, quiz, exact_skill, "BASIC", 3)

    attempt = _submit(
        db_session,
        quiz,
        student,
        [True] * 9 + [False] + [True] * 3 + [True, True, False],
    )
    grade_attempt(db_session, attempt.id)

    rows = {row.skill_id: row for row in _rows(db_session)}
    assert alias_skill.id not in rows
    assert rows[exact_skill.id].level == "BASIC"

    answers = {
        answer.question_id: answer
        for answer in db_session.query(QuizAnswer)
        .filter(QuizAnswer.attempt_id == attempt.id)
        .all()
    }
    radar = {item.skill_code: item for item in compute_skill_radar_report(quiz, answers)}

    assert radar["ALIAS_SKILL"].achieved_level == "NONE"
    assert radar["ALIAS_SKILL"].breakdown["NO_EXPERIENCE"].threshold == 95
    assert radar["EXACT_SKILL"].achieved_level == "BASIC"
    assert radar["EXACT_SKILL"].breakdown["BASIC"].threshold == 50
    assert radar["EXACT_SKILL"].achieved_level == rows[exact_skill.id].level


def test_attained_level_only_increases_and_keeps_the_earning_evidence(
    db_session: Session,
) -> None:
    trainer, student, clazz = _class(db_session)
    skill = _skill(db_session, clazz, "OOP_DESIGN")
    quiz = _quiz(db_session, clazz, trainer)
    _questions(db_session, quiz, skill, "NO_EXPERIENCE", 3)
    _questions(db_session, quiz, skill, "BASIC", 3)
    _questions(db_session, quiz, skill, "INTERMEDIATE", 3)

    first = _submit(db_session, quiz, student, [True] * 6 + [False] * 3)
    grade_attempt(db_session, first.id)
    row = _rows(db_session)[0]
    assert row.level == "BASIC"
    assert row.attempt_id == first.id

    lower = _submit(db_session, quiz, student, [True] * 3 + [False] * 6)
    grade_attempt(db_session, lower.id)
    row = _rows(db_session)[0]
    assert row.level == "BASIC"
    assert row.attempt_id == first.id

    higher = _submit(db_session, quiz, student, [True] * 9)
    grade_attempt(db_session, higher.id)
    row = _rows(db_session)[0]
    assert row.level == "INTERMEDIATE"
    assert row.attempt_id == higher.id


def test_repeated_grading_is_idempotent(db_session: Session) -> None:
    trainer, student, clazz = _class(db_session)
    skill = _skill(db_session, clazz, "OOP_DESIGN")
    quiz = _quiz(db_session, clazz, trainer)
    _questions(db_session, quiz, skill, "NO_EXPERIENCE", 3)
    attempt = _submit(db_session, quiz, student, [True, True, True])

    grade_attempt(db_session, attempt.id)
    first = _rows(db_session)[0]

    grade_attempt(db_session, attempt.id)

    rows = _rows(db_session)
    assert len(rows) == 1
    assert rows[0].id == first.id
    assert rows[0].attempt_id == attempt.id
    assert rows[0].level == first.level


def test_rollback_does_not_grant_attainment(db_session: Session) -> None:
    trainer, student, clazz = _class(db_session)
    skill = _skill(db_session, clazz, "OOP_DESIGN")
    quiz = _quiz(db_session, clazz, trainer)
    _questions(db_session, quiz, skill, "NO_EXPERIENCE", 3)
    attempt = _submit(db_session, quiz, student, [True, True, True])

    grade_attempt(db_session, attempt.id, commit=False)
    db_session.rollback()
    assert _rows(db_session) == []

    grade_attempt(db_session, attempt.id)
    assert len(_rows(db_session)) == 1


def test_lazy_grading_records_attainment(db_session: Session) -> None:
    trainer, student, clazz = _class(db_session)
    skill = _skill(db_session, clazz, "OOP_DESIGN")
    quiz = _quiz(db_session, clazz, trainer)
    _questions(db_session, quiz, skill, "NO_EXPERIENCE", 3)
    attempt = _submit(db_session, quiz, student, [True, True, True])
    attempt.graded_at = None
    db_session.commit()

    _ensure_graded(db_session, attempt)

    assert _rows(db_session)[0].level == "NO_EXPERIENCE"


def test_auto_submit_records_attainment(db_session: Session) -> None:
    trainer, student, clazz = _class(db_session)
    skill = _skill(db_session, clazz, "OOP_DESIGN")
    quiz = _quiz(db_session, clazz, trainer, time_limit_minutes=1)
    _questions(db_session, quiz, skill, "NO_EXPERIENCE", 3)
    attempt = QuizAttempt(
        id=uuid.uuid4(),
        quiz_id=quiz.id,
        student_id=student.id,
        status="IN_PROGRESS",
        started_at=datetime.now(UTC) - timedelta(minutes=10),
    )
    db_session.add(attempt)
    db_session.flush()
    for question in sorted(quiz.questions, key=lambda q: q.order_index):
        db_session.add(
            QuizAnswer(
                attempt_id=attempt.id,
                question_id=question.id,
                selected_option_labels=["A"],
            )
        )
    db_session.commit()

    _finalize(db_session, quiz, attempt, auto=True)

    assert attempt.status == "EXPIRED"
    assert _rows(db_session)[0].level == "NO_EXPERIENCE"


def test_question_without_skill_does_not_create_attainment(db_session: Session) -> None:
    trainer, student, clazz = _class(db_session)
    skill = _skill(db_session, clazz, "OOP_DESIGN")
    quiz = _quiz(db_session, clazz, trainer)
    _questions(db_session, quiz, skill, "NO_EXPERIENCE", 3)
    _question(db_session, quiz, None, "NO_EXPERIENCE")
    attempt = _submit(db_session, quiz, student, [True, True, True, True])

    grade_attempt(db_session, attempt.id)

    rows = _rows(db_session)
    assert len(rows) == 1
    assert rows[0].skill_id == skill.id


def test_concurrent_grading_keeps_the_highest_level(postgres_engine) -> None:
    """Two attempts graded at once must end at the higher level, one row."""
    Base.metadata.create_all(bind=postgres_engine)
    SessionLocal = sessionmaker(
        bind=postgres_engine, autoflush=False, expire_on_commit=False
    )
    setup = SessionLocal()
    trainer, student, clazz = _class(setup)
    skill = _skill(setup, clazz, "OOP_DESIGN")

    low_quiz = _quiz(setup, clazz, trainer)
    _questions(setup, low_quiz, skill, "NO_EXPERIENCE", 3)
    _questions(setup, low_quiz, skill, "BASIC", 3)
    low_attempt = _submit(setup, low_quiz, student, [True] * 6)

    high_quiz = _quiz(setup, clazz, trainer)
    _questions(setup, high_quiz, skill, "NO_EXPERIENCE", 3)
    _questions(setup, high_quiz, skill, "BASIC", 3)
    _questions(setup, high_quiz, skill, "INTERMEDIATE", 3)
    high_attempt = _submit(setup, high_quiz, student, [True] * 9)
    setup.close()

    barrier = Barrier(2)

    def _grade(attempt_id: uuid.UUID) -> None:
        session = SessionLocal()
        try:
            barrier.wait(timeout=10)
            grade_attempt(session, attempt_id, commit=True)
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_grade, low_attempt.id),
            pool.submit(_grade, high_attempt.id),
        ]
        for future in futures:
            future.result(timeout=30)

    check = SessionLocal()
    try:
        rows = check.query(StudentSkillAttainment).all()
        assert len(rows) == 1
        assert rows[0].level == "INTERMEDIATE"
        assert rows[0].attempt_id == high_attempt.id
    finally:
        check.close()


def test_stale_identity_map_cannot_downgrade_attainment(tmp_path) -> None:
    """A session that cached an older row must still respect the locked level."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'attainment.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    setup = SessionLocal()
    try:
        trainer, student, clazz = _class(setup)
        skill = _skill(setup, clazz, "OOP_DESIGN")
        quiz = _quiz(setup, clazz, trainer)
        _questions(setup, quiz, skill, "NO_EXPERIENCE", 3)
        _questions(setup, quiz, skill, "BASIC", 3)
        _questions(setup, quiz, skill, "INTERMEDIATE", 3)
        _questions(setup, quiz, skill, "ADVANCED", 3)
        foundation = _submit(setup, quiz, student, [True] * 3 + [False] * 9)
        intermediate = _submit(setup, quiz, student, [True] * 6 + [False] * 6)
        top = _submit(setup, quiz, student, [True] * 12)
    finally:
        setup.close()

    session_a = SessionLocal()
    try:
        grade_attempt(session_a, foundation.id)
        # Keep the NO_EXPERIENCE row in this session's identity map.
        cached = session_a.query(StudentSkillAttainment).one()
        assert cached.level == "NO_EXPERIENCE"

        session_b = SessionLocal()
        try:
            grade_attempt(session_b, top.id)
        finally:
            session_b.close()

        # session_a still has the stale NO_EXPERIENCE object in memory.
        grade_attempt(session_a, intermediate.id)
    finally:
        session_a.close()

    check = SessionLocal()
    try:
        row = check.query(StudentSkillAttainment).one()
        assert row.level == "ADVANCED"
        assert row.attempt_id == top.id
        assert row.attained_at is not None
    finally:
        check.close()
        engine.dispose()


def test_attainment_upserts_follow_canonical_skill_order(
    db_session: Session, monkeypatch
) -> None:
    """Batch upserts must lock skills in UUID order, not question order."""
    trainer, student, clazz = _class(db_session)
    high_id = uuid.UUID(int=2)
    low_id = uuid.UUID(int=1)
    high = _skill(db_session, clazz, "HIGH_SKILL", skill_id=high_id)
    low = _skill(db_session, clazz, "LOW_SKILL", skill_id=low_id)
    quiz = _quiz(db_session, clazz, trainer)
    attempt = QuizAttempt(
        id=uuid.uuid4(),
        quiz_id=quiz.id,
        student_id=student.id,
        status="SUBMITTED",
        submitted_at=datetime.now(UTC),
    )
    db_session.add(attempt)
    db_session.flush()

    calls: list[uuid.UUID] = []

    def fake_upsert(db, *, student_id, skill_id, level, attempt_id, class_id, attained_at):
        calls.append(skill_id)
        return True

    monkeypatch.setattr(skill_attainment_service, "_upsert", fake_upsert)
    evaluated = {
        str(high.id): {"achieved_level": "BASIC"},
        str(low.id): {"achieved_level": "ADVANCED"},
    }

    skill_attainment_service.record_attempt_attainments(
        db_session, quiz, attempt, {}, evaluated=evaluated
    )

    assert calls == [low_id, high_id]


def test_concurrent_multi_skill_grading_keeps_max_level(postgres_engine) -> None:
    """Two skills in opposite question order must not deadlock and keep the max."""
    Base.metadata.create_all(bind=postgres_engine)
    SessionLocal = sessionmaker(
        bind=postgres_engine, autoflush=False, expire_on_commit=False
    )
    setup = SessionLocal()
    try:
        trainer, student, clazz = _class(setup)
        low_skill = _skill(
            setup, clazz, "LOW_SKILL", skill_id=uuid.UUID(int=101)
        )
        high_skill = _skill(
            setup, clazz, "HIGH_SKILL", skill_id=uuid.UUID(int=102)
        )

        evidence_quiz = _quiz(setup, clazz, trainer)
        _questions(setup, evidence_quiz, low_skill, "NO_EXPERIENCE", 3)
        _questions(setup, evidence_quiz, high_skill, "NO_EXPERIENCE", 3)
        evidence = _submit(setup, evidence_quiz, student, [True] * 6)
        now = datetime.now(UTC)
        setup.add_all(
            [
                StudentSkillAttainment(
                    id=uuid.uuid4(),
                    student_id=student.id,
                    skill_id=low_skill.id,
                    level="NO_EXPERIENCE",
                    attempt_id=evidence.id,
                    class_id=clazz.id,
                    attained_at=now,
                ),
                StudentSkillAttainment(
                    id=uuid.uuid4(),
                    student_id=student.id,
                    skill_id=high_skill.id,
                    level="NO_EXPERIENCE",
                    attempt_id=evidence.id,
                    class_id=clazz.id,
                    attained_at=now,
                ),
            ]
        )
        setup.commit()

        # Attempt A asks low then high; B asks high then low.
        quiz_a = _quiz(setup, clazz, trainer)
        _questions(setup, quiz_a, low_skill, "NO_EXPERIENCE", 3)
        _questions(setup, quiz_a, low_skill, "BASIC", 3)
        _questions(setup, quiz_a, high_skill, "NO_EXPERIENCE", 3)
        _questions(setup, quiz_a, high_skill, "BASIC", 3)
        attempt_a = _submit(setup, quiz_a, student, [True] * 12)

        quiz_b = _quiz(setup, clazz, trainer)
        _questions(setup, quiz_b, high_skill, "NO_EXPERIENCE", 3)
        _questions(setup, quiz_b, high_skill, "BASIC", 3)
        _questions(setup, quiz_b, high_skill, "INTERMEDIATE", 3)
        _questions(setup, quiz_b, low_skill, "NO_EXPERIENCE", 3)
        _questions(setup, quiz_b, low_skill, "BASIC", 3)
        _questions(setup, quiz_b, low_skill, "INTERMEDIATE", 3)
        attempt_b = _submit(setup, quiz_b, student, [True] * 18)
    finally:
        setup.close()

    barrier = Barrier(2)

    def _grade(attempt_id: uuid.UUID) -> None:
        session = SessionLocal()
        try:
            barrier.wait(timeout=10)
            grade_attempt(session, attempt_id, commit=True)
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_grade, attempt_a.id),
            pool.submit(_grade, attempt_b.id),
        ]
        for future in futures:
            future.result(timeout=30)

    check = SessionLocal()
    try:
        rows = {
            row.skill_id: row
            for row in check.query(StudentSkillAttainment).all()
        }
        assert set(rows) == {low_skill.id, high_skill.id}
        for row in rows.values():
            assert row.level == "INTERMEDIATE"
            assert row.attempt_id == attempt_b.id
    finally:
        check.close()
