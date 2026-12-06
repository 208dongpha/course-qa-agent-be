"""API tests for AI-205 student skill profile and teacher class matrix."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import models  # noqa: F401
from app.core.database import Base
from app.core.deps import get_db
from app.core.security import create_access_token
from app.main import app
from app.models.course import Class, ClassTrainer, Enrollment
from app.models.quiz import Quiz, QuizAnswer, QuizAttempt, QuizOption, QuizQuestion
from app.models.skill import ClassSkill, Skill, SkillGroup, StudentSkillAttainment
from app.models.user import Role, User
from app.services.quiz_attempt_service import grade_attempt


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


@pytest.fixture()
def client(db_session: Session) -> TestClient:
    def _override():
        yield db_session

    app.dependency_overrides[get_db] = _override
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _role(db: Session, name: str) -> Role:
    role = db.query(Role).filter_by(name=name).first()
    if role is None:
        role = Role(name=name)
        db.add(role)
        db.flush()
    return role


def _user(
    db: Session,
    role_name: str,
    email: str,
    full_name: str,
    *,
    student_code: str | None = None,
) -> User:
    role = _role(db, role_name)
    user = User(
        id=uuid.uuid4(),
        full_name=full_name,
        email=email,
        role_id=role.id,
        student_code=student_code,
        status="ACTIVE",
    )
    user.role = role
    db.add(user)
    db.flush()
    return user


def _class(db: Session, trainer: User, code: str, name: str) -> Class:
    clazz = Class(
        id=uuid.uuid4(),
        trainer_id=trainer.id,
        code=code,
        name=name,
        credits=3,
        semester="HK1",
        academic_year="2026-2027",
        status="ACTIVE",
    )
    db.add(clazz)
    db.flush()
    return clazz


def _skill(
    db: Session,
    group: SkillGroup,
    code: str,
    *,
    description: str | None = None,
) -> Skill:
    skill = Skill(
        id=uuid.uuid4(),
        group_id=group.id,
        code=code,
        name=code.replace("_", " ").title(),
        category="PROGRAMMING",
        description=description,
    )
    db.add(skill)
    db.flush()
    return skill


def _enroll(db: Session, clazz: Class, student: User) -> None:
    db.add(
        Enrollment(
            id=uuid.uuid4(),
            class_id=clazz.id,
            student_id=student.id,
            status="ACTIVE",
        )
    )
    db.flush()


def _attempt(db: Session, quiz: Quiz, student: User) -> QuizAttempt:
    attempt = QuizAttempt(
        id=uuid.uuid4(),
        quiz_id=quiz.id,
        student_id=student.id,
        status="SUBMITTED",
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()
    return attempt


def _attainment(
    db: Session,
    student: User,
    skill: Skill,
    level: str,
    *,
    attempt: QuizAttempt | None = None,
    clazz: Class | None = None,
) -> None:
    db.add(
        StudentSkillAttainment(
            id=uuid.uuid4(),
            student_id=student.id,
            skill_id=skill.id,
            level=level,
            attempt_id=attempt.id if attempt else None,
            class_id=clazz.id if clazz else None,
            attained_at=datetime.now(UTC),
        )
    )
    db.flush()


def _graded_attempt(
    db: Session,
    clazz: Class,
    trainer: User,
    student: User,
    skill: Skill,
    correctness: list[bool],
) -> QuizAttempt:
    quiz = Quiz(
        id=uuid.uuid4(),
        class_id=clazz.id,
        creator_id=trainer.id,
        title=f"Graded quiz {uuid.uuid4().hex[:8]}",
        passing_percentage=50.0,
        status="PUBLISHED",
    )
    db.add(quiz)
    db.flush()
    questions: list[tuple[QuizQuestion, bool]] = []
    for index, correct in enumerate(correctness):
        question = QuizQuestion(
            id=uuid.uuid4(),
            quiz_id=quiz.id,
            skill_id=skill.id,
            question_type="SINGLE_CHOICE",
            question=f"Question {index} {uuid.uuid4().hex[:6]}",
            points=1.0,
            difficulty="NO_EXPERIENCE",
            order_index=index,
        )
        question.options = [
            QuizOption(
                option_label="A",
                option_text="Correct",
                is_correct=True,
                order_index=0,
            ),
            QuizOption(
                option_label="B",
                option_text="Wrong",
                is_correct=False,
                order_index=1,
            ),
        ]
        db.add(question)
        db.flush()
        questions.append((question, correct))
    attempt = QuizAttempt(
        id=uuid.uuid4(),
        quiz_id=quiz.id,
        student_id=student.id,
        status="SUBMITTED",
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()
    for question, correct in questions:
        db.add(
            QuizAnswer(
                attempt_id=attempt.id,
                question_id=question.id,
                selected_option_labels=["A"] if correct else ["B"],
            )
        )
    db.commit()
    grade_attempt(db, attempt.id)
    return attempt


def _headers(user: User, role: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(str(user.id), role)}"}


@pytest.fixture()
def seed(db_session: Session) -> dict:
    trainer_one = _user(db_session, "TRAINER", "t1@example.com", "Trainer One")
    trainer_two = _user(db_session, "TRAINER", "t2@example.com", "Trainer Two")
    co_trainer = _user(db_session, "TRAINER", "co@example.com", "Co Trainer")
    admin = _user(db_session, "ADMIN", "admin@example.com", "Admin")
    student_one = _user(
        db_session, "STUDENT", "s1@example.com", "Student One", student_code="SV001"
    )
    student_two = _user(
        db_session, "STUDENT", "s2@example.com", "Student Two", student_code="SV002"
    )
    student_three = _user(
        db_session, "STUDENT", "s3@example.com", "Student Three", student_code="SV003"
    )
    student_four = _user(
        db_session, "STUDENT", "s4@example.com", "Student Four", student_code="SV004"
    )

    class_a = _class(db_session, trainer_one, "A-205", "Class Alpha")
    class_b = _class(db_session, trainer_two, "B-205", "Class Bravo Secret")
    class_empty = _class(db_session, trainer_one, "C-205", "Class Charlie Empty")

    _enroll(db_session, class_a, student_one)
    _enroll(db_session, class_a, student_three)
    _enroll(db_session, class_b, student_two)
    _enroll(db_session, class_b, student_four)
    _enroll(db_session, class_empty, student_one)
    db_session.add(
        ClassTrainer(id=uuid.uuid4(), class_id=class_a.id, trainer_id=co_trainer.id)
    )

    group = SkillGroup(
        id=uuid.uuid4(), code="PROG", name="Programming", description="Programming"
    )
    db_session.add(group)
    db_session.flush()
    skill_one = _skill(
        db_session, group, "OOP_DESIGN", description="Design object-oriented systems."
    )
    skill_two = _skill(db_session, group, "SQL_DATABASE")
    skill_three = _skill(db_session, group, "TESTING")
    db_session.add_all(
        [
            ClassSkill(id=uuid.uuid4(), class_id=class_a.id, skill_id=skill_one.id),
            ClassSkill(id=uuid.uuid4(), class_id=class_a.id, skill_id=skill_two.id),
            ClassSkill(id=uuid.uuid4(), class_id=class_b.id, skill_id=skill_three.id),
        ]
    )

    quiz_b = Quiz(
        id=uuid.uuid4(),
        class_id=class_b.id,
        creator_id=trainer_two.id,
        title="Bravo Diagnostic",
        status="PUBLISHED",
    )
    quiz_a = Quiz(
        id=uuid.uuid4(),
        class_id=class_a.id,
        creator_id=trainer_one.id,
        title="Alpha Diagnostic",
        status="PUBLISHED",
    )
    db_session.add_all([quiz_b, quiz_a])
    db_session.flush()
    attempt_one = _attempt(db_session, quiz_b, student_one)
    attempt_one.total_score = 5.0
    attempt_one.max_score = 6.0
    attempt_three = _attempt(db_session, quiz_a, student_three)
    attempt_two = _attempt(db_session, quiz_b, student_two)

    # Student one's OOP level was earned in another class; the matrix must show
    # the global level but never that class/attempt as evidence.
    _attainment(
        db_session,
        student_one,
        skill_one,
        "ADVANCED",
        attempt=attempt_one,
        clazz=class_b,
    )
    _attainment(
        db_session,
        student_three,
        skill_one,
        "BASIC",
        attempt=attempt_three,
        clazz=class_a,
    )
    _attainment(
        db_session,
        student_two,
        skill_three,
        "NO_EXPERIENCE",
        attempt=attempt_two,
        clazz=class_b,
    )
    db_session.commit()

    return {
        "trainer_one": trainer_one,
        "trainer_two": trainer_two,
        "co_trainer": co_trainer,
        "admin": admin,
        "student_one": student_one,
        "student_two": student_two,
        "student_three": student_three,
        "student_four": student_four,
        "class_a": class_a,
        "class_b": class_b,
        "class_empty": class_empty,
        "skill_one": skill_one,
        "skill_two": skill_two,
        "skill_three": skill_three,
    }


def test_skill_profile_requires_authentication(client: TestClient) -> None:
    for path in (
        "/api/skills/me/achievements",
        "/api/skills/me/classes",
        "/api/skills/classes/00000000-0000-0000-0000-000000000001/matrix",
    ):
        assert client.get(path).status_code == 401


def test_teacher_cannot_read_a_student_profile(
    client: TestClient, seed: dict
) -> None:
    res = client.get(
        "/api/skills/me/achievements", headers=_headers(seed["trainer_one"], "trainer")
    )
    assert res.status_code == 403


def test_achievements_come_from_the_token_identity_and_exclude_unassessed(
    client: TestClient, seed: dict
) -> None:
    res = client.get(
        f"/api/skills/me/achievements?student_id={seed['student_two'].id}",
        headers=_headers(seed["student_one"], "student"),
    )
    assert res.status_code == 200
    skills = res.json()["skills"]
    assert [item["code"] for item in skills] == ["OOP_DESIGN"]
    assert skills[0]["level"] == "ADVANCED"
    assert skills[0]["group_name"] == "Programming"
    assert skills[0]["evidence"]["class_code"] == "B-205"
    assert skills[0]["evidence"]["class_name"] == "Class Bravo Secret"
    assert skills[0]["evidence"]["quiz_title"] == "Bravo Diagnostic"
    codes = {item["code"] for item in skills}
    assert "SQL_DATABASE" not in codes
    assert "TESTING" not in codes


def test_student_without_attainment_has_an_empty_achievement_list(
    client: TestClient, seed: dict
) -> None:
    res = client.get(
        "/api/skills/me/achievements",
        headers=_headers(seed["student_four"], "student"),
    )
    assert res.status_code == 200
    assert res.json()["skills"] == []


def test_student_class_skills_include_not_assessed_skills(
    client: TestClient, seed: dict
) -> None:
    res = client.get(
        "/api/skills/me/classes", headers=_headers(seed["student_one"], "student")
    )
    assert res.status_code == 200
    classes = res.json()["classes"]
    assert [item["class_code"] for item in classes] == ["A-205", "C-205"]
    alpha = classes[0]
    assert alpha["class_name"] == "Class Alpha"
    by_code = {item["code"]: item for item in alpha["skills"]}
    assert by_code["OOP_DESIGN"]["assessed"] is True
    assert by_code["OOP_DESIGN"]["status"] == "ATTAINED"
    assert by_code["OOP_DESIGN"]["level"] == "ADVANCED"
    assert by_code["SQL_DATABASE"]["assessed"] is False
    assert by_code["SQL_DATABASE"]["status"] == "NOT_ASSESSED"
    assert by_code["SQL_DATABASE"]["level"] is None
    assert classes[1]["class_code"] == "C-205"
    assert classes[1]["skills"] == []


def test_student_only_sees_classes_they_are_enrolled_in(
    client: TestClient, seed: dict
) -> None:
    res = client.get(
        "/api/skills/me/classes", headers=_headers(seed["student_one"], "student")
    )
    codes = {item["class_code"] for item in res.json()["classes"]}
    assert "B-205" not in codes


def test_student_class_skills_expose_the_skill_description(
    client: TestClient, seed: dict
) -> None:
    """AC-02: the syllabus block needs name, group and a short description."""
    res = client.get(
        "/api/skills/me/classes", headers=_headers(seed["student_one"], "student")
    )
    assert res.status_code == 200
    alpha = next(c for c in res.json()["classes"] if c["class_code"] == "A-205")
    by_code = {item["code"]: item for item in alpha["skills"]}
    assert by_code["OOP_DESIGN"]["description"] == "Design object-oriented systems."


def test_student_class_skills_description_is_null_when_skill_has_none(
    client: TestClient, seed: dict
) -> None:
    """A skill created without a description must not break the payload."""
    res = client.get(
        "/api/skills/me/classes", headers=_headers(seed["student_one"], "student")
    )
    assert res.status_code == 200
    alpha = next(c for c in res.json()["classes"] if c["class_code"] == "A-205")
    by_code = {item["code"]: item for item in alpha["skills"]}
    assert by_code["SQL_DATABASE"]["description"] is None


def test_teacher_matrix_own_class_and_global_level(
    client: TestClient, seed: dict
) -> None:
    res = client.get(
        f"/api/skills/classes/{seed['class_a'].id}/matrix",
        headers=_headers(seed["trainer_one"], "trainer"),
    )
    assert res.status_code == 200
    body = res.json()
    assert [item["code"] for item in body["skills"]] == [
        "OOP_DESIGN",
        "SQL_DATABASE",
    ]
    assert [item["student_code"] for item in body["students"]] == ["SV001", "SV003"]
    rows = {row["student_id"]: row for row in body["rows"]}
    one = rows[str(seed["student_one"].id)]
    three = rows[str(seed["student_three"].id)]
    assert one["levels"][0]["status"] == "ATTAINED"
    assert one["levels"][0]["level"] == "ADVANCED"
    assert one["levels"][1]["status"] == "NOT_ASSESSED"
    assert one["levels"][1]["level"] is None
    assert three["levels"][0]["status"] == "ATTAINED"
    assert three["levels"][0]["level"] == "BASIC"
    assert body["total_students"] == 2
    assert body["page"] == 1
    assert body["page_size"] == 50


def test_teacher_matrix_does_not_leak_evidence_outside_the_class(
    client: TestClient, seed: dict
) -> None:
    res = client.get(
        f"/api/skills/classes/{seed['class_a'].id}/matrix",
        headers=_headers(seed["trainer_one"], "trainer"),
    )
    text = res.text
    assert "Bravo Diagnostic" not in text
    assert "Class Bravo Secret" not in text
    assert str(seed["class_b"].id) not in text
    assert "attempt_id" not in text
    assert "attained_at" not in text


def test_co_trainer_and_admin_can_read_the_matrix(
    client: TestClient, seed: dict
) -> None:
    for user, role in (("co_trainer", "trainer"), ("admin", "admin")):
        res = client.get(
            f"/api/skills/classes/{seed['class_a'].id}/matrix",
            headers=_headers(seed[user], role),
        )
        assert res.status_code == 200, user


def test_other_trainer_and_student_cannot_read_the_matrix(
    client: TestClient, seed: dict
) -> None:
    other = client.get(
        f"/api/skills/classes/{seed['class_a'].id}/matrix",
        headers=_headers(seed["trainer_two"], "trainer"),
    )
    assert other.status_code == 403
    student = client.get(
        f"/api/skills/classes/{seed['class_a'].id}/matrix",
        headers=_headers(seed["student_one"], "student"),
    )
    assert student.status_code == 403


def test_matrix_paginates_students_and_validates_bounds(
    client: TestClient, seed: dict
) -> None:
    headers = _headers(seed["trainer_one"], "trainer")
    first = client.get(
        f"/api/skills/classes/{seed['class_a'].id}/matrix?page=1&page_size=1",
        headers=headers,
    )
    second = client.get(
        f"/api/skills/classes/{seed['class_a'].id}/matrix?page=2&page_size=1",
        headers=headers,
    )
    assert [item["student_code"] for item in first.json()["students"]] == ["SV001"]
    assert [item["student_code"] for item in second.json()["students"]] == ["SV003"]
    assert first.json()["total_students"] == 2
    assert (
        client.get(
            f"/api/skills/classes/{seed['class_a'].id}/matrix?page_size=101",
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        client.get(
            f"/api/skills/classes/{seed['class_a'].id}/matrix?page=0",
            headers=headers,
        ).status_code
        == 422
    )


def test_assessed_status_distinguishes_failed_untouched_and_attained(
    client: TestClient, db_session: Session
) -> None:
    trainer = _user(db_session, "TRAINER", "status.t@example.com", "Status Trainer")
    failed = _user(
        db_session, "STUDENT", "status.f@example.com", "Failed Student", student_code="S1"
    )
    untouched = _user(
        db_session,
        "STUDENT",
        "status.u@example.com",
        "Untouched Student",
        student_code="S2",
    )
    attained = _user(
        db_session,
        "STUDENT",
        "status.a@example.com",
        "Attained Student",
        student_code="S3",
    )
    clazz = _class(db_session, trainer, "STATUS-205", "Status Class")
    group = SkillGroup(
        id=uuid.uuid4(), code="STATUS", name="Status", description="Status"
    )
    db_session.add(group)
    db_session.flush()
    skill = _skill(db_session, group, "STATUS_SKILL")
    db_session.add(
        ClassSkill(id=uuid.uuid4(), class_id=clazz.id, skill_id=skill.id)
    )
    for student in (failed, untouched, attained):
        _enroll(db_session, clazz, student)
    db_session.commit()

    # Failed attempt: graded (graded_at set), zero level, no attainment row.
    _graded_attempt(
        db_session, clazz, trainer, failed, skill, [False, False, False]
    )
    # Prior attainment, then a later failing attempt: level must not drop.
    _graded_attempt(
        db_session, clazz, trainer, attained, skill, [True, True, True]
    )
    _graded_attempt(
        db_session, clazz, trainer, attained, skill, [False, False, False]
    )

    failed_classes = client.get(
        "/api/skills/me/classes", headers=_headers(failed, "student")
    ).json()["classes"]
    failed_skill = failed_classes[0]["skills"][0]
    assert failed_skill["assessed"] is True
    assert failed_skill["status"] == "NOT_ATTAINED"
    assert failed_skill["level"] is None
    assert (
        db_session.query(StudentSkillAttainment)
        .filter(
            StudentSkillAttainment.student_id == failed.id,
            StudentSkillAttainment.skill_id == skill.id,
        )
        .count()
        == 0
    )
    assert (
        client.get(
            "/api/skills/me/achievements", headers=_headers(failed, "student")
        ).json()["skills"]
        == []
    )

    untouched_classes = client.get(
        "/api/skills/me/classes", headers=_headers(untouched, "student")
    ).json()["classes"]
    untouched_skill = untouched_classes[0]["skills"][0]
    assert untouched_skill["assessed"] is False
    assert untouched_skill["status"] == "NOT_ASSESSED"
    assert untouched_skill["level"] is None

    attained_skill = client.get(
        "/api/skills/me/classes", headers=_headers(attained, "student")
    ).json()["classes"][0]["skills"][0]
    assert attained_skill["assessed"] is True
    assert attained_skill["status"] == "ATTAINED"
    assert attained_skill["level"] == "NO_EXPERIENCE"

    matrix = client.get(
        f"/api/skills/classes/{clazz.id}/matrix",
        headers=_headers(trainer, "trainer"),
    ).json()
    cells = {
        row["student_id"]: row["levels"][0] for row in matrix["rows"]
    }
    assert cells[str(failed.id)]["status"] == "NOT_ATTAINED"
    assert cells[str(failed.id)]["level"] is None
    assert cells[str(untouched.id)]["status"] == "NOT_ASSESSED"
    assert cells[str(untouched.id)]["level"] is None
    assert cells[str(attained.id)]["status"] == "ATTAINED"
    assert cells[str(attained.id)]["level"] == "NO_EXPERIENCE"
    assert "attempt_id" not in client.get(
        f"/api/skills/classes/{clazz.id}/matrix",
        headers=_headers(trainer, "trainer"),
    ).text


def test_achievement_evidence_uses_the_attempt_that_earned_the_level(
    client: TestClient, db_session: Session, seed: dict
) -> None:
    newer = QuizAttempt(
        id=uuid.uuid4(),
        quiz_id=db_session.query(Quiz.id)
        .filter(Quiz.title == "Bravo Diagnostic")
        .scalar(),
        student_id=seed["student_one"].id,
        status="SUBMITTED",
        submitted_at=datetime.now(UTC),
        graded_at=datetime.now(UTC),
        total_score=1.0,
        max_score=6.0,
    )
    db_session.add(newer)
    db_session.commit()

    res = client.get(
        "/api/skills/me/achievements",
        headers=_headers(seed["student_one"], "student"),
    )
    evidence = res.json()["skills"][0]["evidence"]
    assert evidence["score"] == 5.0
    assert evidence["max_score"] == 6.0
    assert evidence["percentage"] == 83.33
    assert evidence["quiz_title"] == "Bravo Diagnostic"


def test_achievement_evidence_can_be_unavailable_without_faking_scores(
    client: TestClient, db_session: Session
) -> None:
    student = _user(db_session, "STUDENT", "noev.s@example.com", "No Evidence Student")
    group = SkillGroup(id=uuid.uuid4(), code="NOEV", name="No Evidence")
    db_session.add(group)
    db_session.flush()
    skill = _skill(db_session, group, "NO_EVIDENCE_SKILL")
    _attainment(db_session, student, skill, "BASIC")
    db_session.commit()

    res = client.get(
        "/api/skills/me/achievements", headers=_headers(student, "student")
    )
    evidence = res.json()["skills"][0]["evidence"]
    assert evidence is None


def test_achievement_score_zero_and_get_has_no_side_effects(
    client: TestClient, db_session: Session
) -> None:
    trainer = _user(db_session, "TRAINER", "zero.t@example.com", "Zero Trainer")
    student = _user(db_session, "STUDENT", "zero.s@example.com", "Zero Student")
    clazz = _class(db_session, trainer, "ZERO-205", "Zero Class")
    group = SkillGroup(id=uuid.uuid4(), code="ZERO", name="Zero")
    db_session.add(group)
    db_session.flush()
    skill = _skill(db_session, group, "ZERO_SKILL")
    quiz = Quiz(
        id=uuid.uuid4(),
        class_id=clazz.id,
        creator_id=trainer.id,
        title="Zero Score Quiz",
        status="PUBLISHED",
    )
    db_session.add(quiz)
    db_session.flush()
    attempt = QuizAttempt(
        id=uuid.uuid4(),
        quiz_id=quiz.id,
        student_id=student.id,
        status="SUBMITTED",
        submitted_at=datetime.now(UTC),
        graded_at=datetime.now(UTC),
        total_score=0.0,
        max_score=6.0,
    )
    db_session.add(attempt)
    db_session.flush()
    _attainment(db_session, student, skill, "NO_EXPERIENCE", attempt=attempt, clazz=clazz)
    db_session.commit()
    before = db_session.query(StudentSkillAttainment).count()

    res = client.get(
        "/api/skills/me/achievements", headers=_headers(student, "student")
    )
    evidence = res.json()["skills"][0]["evidence"]
    assert evidence["score"] == 0.0
    assert evidence["max_score"] == 6.0
    assert evidence["percentage"] == 0.0
    assert db_session.query(StudentSkillAttainment).count() == before


def test_matrix_cells_never_expose_achievement_evidence(
    client: TestClient, seed: dict
) -> None:
    res = client.get(
        f"/api/skills/classes/{seed['class_a'].id}/matrix",
        headers=_headers(seed["trainer_one"], "trainer"),
    )
    cell = res.json()["rows"][0]["levels"][0]
    assert set(cell) == {"skill_id", "status", "level"}
    assert "evidence" not in res.text
    assert "score" not in res.text
