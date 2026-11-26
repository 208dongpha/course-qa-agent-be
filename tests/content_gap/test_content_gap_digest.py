"""AI-196 — weekly content gap digest, grouped by unit with a week-over-week delta."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models.chat import ChatMessage, ChatSession
from app.models.content_gap_digest import ContentGapDigest
from app.models.course import Class, Enrollment
from app.models.document import Document, SyllabusUnit
from app.models.user import Role, User
from app.services import content_gap_digest_service as digest_service

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()

    trainer_role = Role(name="TRAINER")
    student_role = Role(name="STUDENT")
    session.add_all([trainer_role, student_role])
    session.flush()

    trainer = User(role_id=trainer_role.id, email="t@test.vn", full_name="Trainer")
    session.add(trainer)
    session.flush()

    clazz = Class(
        trainer_id=trainer.id,
        code="CS-DIGEST",
        name="Digest Class",
        semester="1",
        academic_year="2026-2027",
    )
    session.add(clazz)
    session.flush()

    students = []
    for index in range(4):
        student = User(
            role_id=student_role.id,
            email=f"digest{index}@test.vn",
            full_name=f"Digest {index}",
        )
        session.add(student)
        session.flush()
        session.add(Enrollment(class_id=clazz.id, student_id=student.id, status="ACTIVE"))
        students.append(student)

    syllabus = Document(
        class_id=clazz.id,
        uploaded_by=trainer.id,
        file_name="syllabus.xlsx",
        file_type="xlsx",
        mime_type="application/vnd.ms-excel",
        status="indexed",
    )
    session.add(syllabus)
    session.flush()

    units = []
    for number, title in ((1, "Pointer Arithmetic and Memory"), (2, "Dynamic Programming")):
        unit = SyllabusUnit(
            class_id=clazz.id,
            document_id=syllabus.id,
            unit_number=number,
            unit_title=title,
            content=f"Unit {number} content",
        )
        session.add(unit)
        units.append(unit)

    session.commit()
    session.info["class_id"] = clazz.id
    session.info["students"] = [student.id for student in students]
    session.info["units"] = units
    session.info["syllabus_id"] = syllabus.id
    return session


def _ask(db, *, student_id, question, when, web=False, citations=None):
    session = ChatSession(user_id=student_id, class_id=db.info["class_id"])
    db.add(session)
    db.flush()
    user_message = ChatMessage(
        session_id=session.id, role="USER", content=question, created_at=when
    )
    db.add(user_message)
    db.flush()
    db.add(
        ChatMessage(
            session_id=session.id,
            role="ASSISTANT",
            content="Answer",
            used_web_search=web,
            parent_message_id=user_message.id,
            citations=citations,
            created_at=when,
        )
    )
    db.commit()


# --- AC-01: a separate 7-day window ---------------------------------------


def test_digest_window_is_seven_days_and_excludes_today():
    start, end, previous_start, previous_end = digest_service.digest_window(now=NOW)

    assert (end - start).days == 7
    assert end == datetime(2026, 11, 26, tzinfo=UTC)
    assert previous_end == start
    assert (previous_end - previous_start).days == 7


def test_digest_window_length_is_configurable():
    start, end, _, _ = digest_service.digest_window(now=NOW, window_days=14)

    assert (end - start).days == 14


# --- AC-02: counts and the week-over-week delta ---------------------------


def test_digest_counts_questions_students_and_delta(db):
    students = db.info["students"]
    # This week: two students ask about pointers.
    _ask(
        db,
        student_id=students[0],
        question="How does pointer arithmetic work?",
        when=NOW - timedelta(days=1),
    )
    _ask(
        db,
        student_id=students[1],
        question="Pointer arithmetic example?",
        when=NOW - timedelta(days=2),
    )
    # Last week: one student asked about pointers.
    _ask(
        db,
        student_id=students[0],
        question="Pointer arithmetic basics?",
        when=NOW - timedelta(days=9),
    )

    digest = digest_service.generate_digest(db, db.info["class_id"], now=NOW)

    pointer = next(unit for unit in digest.units if unit.unit_number == 1)
    assert pointer.question_count == 2
    assert pointer.distinct_students == 2
    assert pointer.previous_question_count == 1
    assert pointer.previous_distinct_students == 1
    assert pointer.question_delta == 1
    assert pointer.student_delta == 1


def test_digest_reports_a_negative_delta_when_a_unit_improves(db):
    students = db.info["students"]
    _ask(
        db,
        student_id=students[0],
        question="Dynamic programming table?",
        when=NOW - timedelta(days=1),
    )
    for offset in (8, 9, 10):
        _ask(
            db,
            student_id=students[offset % 4],
            question="Dynamic programming recurrence?",
            when=NOW - timedelta(days=offset),
        )

    digest = digest_service.generate_digest(db, db.info["class_id"], now=NOW)

    dp = next(unit for unit in digest.units if unit.unit_number == 2)
    assert dp.question_count == 1
    assert dp.previous_question_count == 3
    assert dp.question_delta == -2


# --- AC-03: attribution to a unit -----------------------------------------


def test_questions_are_attributed_to_the_matching_unit(db):
    students = db.info["students"]
    _ask(
        db,
        student_id=students[0],
        question="Explain dynamic programming memoization",
        when=NOW - timedelta(days=1),
    )
    _ask(
        db,
        student_id=students[1],
        question="What is pointer arithmetic?",
        when=NOW - timedelta(days=1),
    )

    digest = digest_service.generate_digest(db, db.info["class_id"], now=NOW)

    by_number = {unit.unit_number: unit for unit in digest.units}
    assert by_number[1].question_count == 1
    assert by_number[2].question_count == 1
    assert by_number[1].unit_title == "Pointer Arithmetic and Memory"


def test_a_cited_linked_document_wins_over_text_matching(db):
    students = db.info["students"]
    # A material explicitly linked to unit 2, even though the question text
    # mentions pointers (unit 1).
    material = Document(
        class_id=db.info["class_id"],
        uploaded_by=db.query(User).filter(User.email == "t@test.vn").one().id,
        file_name="dp-lab.pdf",
        file_type="pdf",
        mime_type="application/pdf",
        status="indexed",
        syllabus_document_id=db.info["syllabus_id"],
        syllabus_unit_number=2,
    )
    db.add(material)
    db.commit()

    _ask(
        db,
        student_id=students[0],
        question="Pointer arithmetic in the lab?",
        when=NOW - timedelta(days=1),
        citations=[{"document_id": str(material.id), "kind": "curriculum"}],
    )

    digest = digest_service.generate_digest(db, db.info["class_id"], now=NOW)

    by_number = {unit.unit_number: unit for unit in digest.units}
    assert by_number[2].question_count == 1
    assert by_number[1].question_count == 0


def test_unmatched_questions_land_in_an_unassigned_bucket(db):
    students = db.info["students"]
    _ask(
        db,
        student_id=students[0],
        question="What is the exam format?",
        when=NOW - timedelta(days=1),
    )

    digest = digest_service.generate_digest(db, db.info["class_id"], now=NOW)

    unassigned = next(unit for unit in digest.units if unit.unit_number is None)
    assert unassigned.unit_title == digest_service.UNASSIGNED_TITLE
    assert unassigned.question_count == 1
    # Totals still add up: nothing is silently dropped.
    assert digest.total_questions == 1


# --- AC-05: aggregates only ------------------------------------------------


def test_stored_rows_hold_no_question_text_or_student_identity(db):
    students = db.info["students"]
    _ask(
        db,
        student_id=students[0],
        question="A very specific question about pointer arithmetic",
        when=NOW - timedelta(days=1),
    )

    digest_service.generate_digest(db, db.info["class_id"], now=NOW)

    rows = db.query(ContentGapDigest).all()
    assert rows
    columns = {column.name for column in ContentGapDigest.__table__.columns}
    assert "question" not in columns
    assert "student_id" not in columns
    for row in rows:
        for value in vars(row).values():
            if isinstance(value, str):
                assert "very specific question" not in value
                assert str(students[0]) not in value


# --- AC-04: on-demand and scheduled generation ----------------------------


def test_generation_is_idempotent_per_window(db):
    students = db.info["students"]
    _ask(db, student_id=students[0], question="Pointer arithmetic?", when=NOW - timedelta(days=1))

    digest_service.generate_digest(db, db.info["class_id"], now=NOW)
    digest_service.generate_digest(db, db.info["class_id"], now=NOW)

    assert db.query(ContentGapDigest).count() == len(
        digest_service.generate_digest(db, db.info["class_id"], now=NOW).units
    )


def test_read_digest_returns_the_latest_snapshot(db):
    students = db.info["students"]
    _ask(db, student_id=students[0], question="Pointer arithmetic?", when=NOW - timedelta(days=1))
    digest_service.generate_digest(db, db.info["class_id"], now=NOW)

    stored = digest_service.read_digest(db, db.info["class_id"])

    assert stored is not None
    assert stored.total_questions == 1
    assert stored.window_days == 7


def test_read_digest_is_none_before_any_generation(db):
    assert digest_service.read_digest(db, db.info["class_id"]) is None


def test_scheduled_pass_generates_only_missing_windows(db):
    students = db.info["students"]
    _ask(db, student_id=students[0], question="Pointer arithmetic?", when=NOW - timedelta(days=1))

    first = digest_service.generate_due_digests(db, now=NOW)
    second = digest_service.generate_due_digests(db, now=NOW)

    assert first == 1
    assert second == 0, "a stored window must not be regenerated"


def test_scheduled_pass_survives_one_failing_class(db, monkeypatch):
    original = digest_service.generate_digest
    calls = {"n": 0}

    def flaky(session, class_id, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return original(session, class_id, **kwargs)

    monkeypatch.setattr(digest_service, "generate_digest", flaky)

    # One class, so the single failure is swallowed and reported as zero.
    assert digest_service.generate_due_digests(db, now=NOW) == 0
