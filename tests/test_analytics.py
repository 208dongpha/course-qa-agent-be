"""Tests for the teacher analytics endpoint (AI-214).

Covers AC-01, AC-02, AC-04 and AC-06 for the two remaining aggregates:
- AC-01, AC-02: questions over time and answer quality come from real backend
  aggregates, never from a paginated page the client would have to count
- AC-04: an empty class renders an empty state, not an error
- AC-06: each aggregate block is verified independently
"""

import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.core.database as dbmod
from app import models  # noqa: F401
from app.config import settings
from app.core.database import Base, get_session_local, reset_engine
from app.core.deps import get_db
from app.core.seed import seed_database
from app.main import app
from app.models.chat import ChatMessage, ChatSession
from app.models.course import Class
from app.models.user import User
from app.services import analytics_service

TEST_DB_URL = "sqlite://"
SEEDED_CLASS_CODE = "CS101-FA26-001"
TRAINER_EMAIL = "teacher@academic.edu.vn"
TRAINER_PASSWORD = "Teacher@123"
STUDENT_EMAIL = "student@academic.edu.vn"
STUDENT_PASSWORD = "Student@123"


@pytest.fixture()
def db_session(monkeypatch: pytest.MonkeyPatch) -> Generator[Session, None, None]:
    """Isolated in-memory SQLite session with the standard seed data."""
    reset_engine()
    monkeypatch.setattr(settings, "database_url", TEST_DB_URL)
    monkeypatch.setattr(settings, "email_dry_run", True)

    engine = create_engine(
        TEST_DB_URL,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    dbmod._engine = engine
    dbmod._SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    dbmod._db_url = TEST_DB_URL
    Base.metadata.create_all(bind=engine)

    SessionLocal = get_session_local(TEST_DB_URL)
    db: Session = SessionLocal()
    try:
        seed_database(db)
        yield db
    finally:
        db.close()
        engine.dispose()
        reset_engine()


@pytest.fixture()
def client(db_session: Session) -> Generator[TestClient, None, None]:
    """TestClient with the get_db dependency pointed at the in-memory session."""

    def _override() -> Generator[Session, None, None]:
        yield db_session

    app.dependency_overrides[get_db] = _override
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture()
def class_id(db_session: Session) -> uuid.UUID:
    clazz = db_session.query(Class).filter(Class.code == SEEDED_CLASS_CODE).first()
    assert clazz is not None
    return clazz.id


def _login(client: TestClient, email: str, password: str) -> dict[str, str]:
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _trainer_headers(client: TestClient) -> dict[str, str]:
    return _login(client, TRAINER_EMAIL, TRAINER_PASSWORD)


def _student_headers(client: TestClient) -> dict[str, str]:
    return _login(client, STUDENT_EMAIL, STUDENT_PASSWORD)


def _url(class_id: uuid.UUID, days: int | None = None) -> str:
    base = f"/api/classes/{class_id}/analytics"
    return base if days is None else f"{base}?days={days}"


def _session_for(db: Session, class_id: uuid.UUID, user_id: uuid.UUID) -> ChatSession:
    session = ChatSession(user_id=user_id, class_id=class_id, title="Test session")
    db.add(session)
    db.commit()
    return session


def _seed_turn(
    db: Session,
    session: ChatSession,
    question: str,
    feedback: str | None = None,
    used_web: bool = False,
    created_at: datetime | None = None,
) -> tuple[ChatMessage, ChatMessage]:
    """Insert one USER + one ASSISTANT message, optionally rated."""
    when = created_at or datetime.now(UTC)
    user_message = ChatMessage(
        session_id=session.id, role="USER", content=question, created_at=when
    )
    db.add(user_message)
    db.flush()
    assistant_message = ChatMessage(
        session_id=session.id,
        role="ASSISTANT",
        content="answer",
        feedback=feedback,
        used_web_search=used_web,
        parent_message_id=user_message.id,
        created_at=when,
    )
    db.add(assistant_message)
    db.commit()
    return user_message, assistant_message


def _seeded_student(db: Session) -> User:
    student = db.query(User).filter(User.email == STUDENT_EMAIL).first()
    assert student is not None
    return student


# ============================================================================
# Access control and validation
# ============================================================================


def test_analytics_unauthenticated_returns_401(client: TestClient, class_id: uuid.UUID) -> None:
    assert client.get(_url(class_id)).status_code == 401


def test_analytics_requires_class_teacher(client: TestClient, class_id: uuid.UUID) -> None:
    res = client.get(_url(class_id), headers=_student_headers(client))
    assert res.status_code == 403


def test_analytics_unknown_class_returns_404(client: TestClient) -> None:
    res = client.get(_url(uuid.uuid4()), headers=_trainer_headers(client))
    assert res.status_code == 404
    assert res.json()["detail"] == "Class not found."


def test_analytics_rejects_invalid_days(client: TestClient, class_id: uuid.UUID) -> None:
    headers = _trainer_headers(client)
    for days in (15, 0, -1, 365):
        res = client.get(_url(class_id, days), headers=headers)
        assert res.status_code == 422, days
        assert "days must be one of" in res.json()["detail"]


# ============================================================================
# AC-04: empty class
# ============================================================================


def test_analytics_empty_class_returns_is_empty(client: TestClient, class_id: uuid.UUID) -> None:
    body = client.get(_url(class_id), headers=_trainer_headers(client)).json()
    assert body["is_empty"] is True
    assert body["totals"]["questions"] == 0
    # The series is still dense so the chart has an axis to draw.
    assert len(body["questions_over_time"]["points"]) == 30


# ============================================================================
# AC-01 / AC-02: questions over time
# ============================================================================


def test_questions_over_time_has_one_point_per_day(
    client: TestClient, db_session: Session, class_id: uuid.UUID
) -> None:
    session = _session_for(db_session, class_id, _seeded_student(db_session).id)
    _seed_turn(db_session, session, "how do pointers work")

    body = client.get(_url(class_id, 7), headers=_trainer_headers(client)).json()
    points = body["questions_over_time"]["points"]

    assert len(points) == 7
    assert points[-1]["questions"] == 1
    assert all(point["questions"] == 0 for point in points[:-1])


def test_questions_over_time_counts_only_window(
    client: TestClient, db_session: Session, class_id: uuid.UUID
) -> None:
    session = _session_for(db_session, class_id, _seeded_student(db_session).id)
    now = datetime.now(UTC)
    _seed_turn(db_session, session, "old question", created_at=now - timedelta(days=30))
    _seed_turn(db_session, session, "fresh question", created_at=now)

    body = client.get(_url(class_id, 7), headers=_trainer_headers(client)).json()
    assert body["totals"]["questions"] == 1
    assert sum(point["questions"] for point in body["questions_over_time"]["points"]) == 1


# ============================================================================
# AC-01 / AC-02: answer quality
# ============================================================================


def test_answer_quality_counts_feedback(
    client: TestClient, db_session: Session, class_id: uuid.UUID
) -> None:
    session = _session_for(db_session, class_id, _seeded_student(db_session).id)
    _seed_turn(db_session, session, "q1", feedback="helpful")
    _seed_turn(db_session, session, "q2", feedback="helpful")
    _seed_turn(db_session, session, "q3", feedback="not_helpful")
    _seed_turn(db_session, session, "q4")

    quality = client.get(_url(class_id), headers=_trainer_headers(client)).json()["answer_quality"]

    assert quality["helpful"] == 2
    assert quality["not_helpful"] == 1
    assert quality["no_feedback"] == 1


def test_answer_quality_counts_every_answer_including_web_consent(
    client: TestClient, db_session: Session, class_id: uuid.UUID
) -> None:
    session = _session_for(db_session, class_id, _seeded_student(db_session).id)
    _, answer = _seed_turn(db_session, session, "how do pointers work", feedback="helpful")

    # A web-consent answer hangs off the course answer, so its parent is an
    # ASSISTANT message. It is still an answer and must be counted.
    db_session.add(
        ChatMessage(
            session_id=session.id,
            role="ASSISTANT",
            content="web answer",
            feedback="not_helpful",
            used_web_search=True,
            parent_message_id=answer.id,
            created_at=datetime.now(UTC),
        )
    )
    db_session.commit()

    quality = client.get(_url(class_id), headers=_trainer_headers(client)).json()["answer_quality"]

    assert quality["helpful"] == 1
    assert quality["not_helpful"] == 1
    assert quality["no_feedback"] == 0


def test_answer_quality_helpful_rate_rounding(
    client: TestClient, db_session: Session, class_id: uuid.UUID
) -> None:
    session = _session_for(db_session, class_id, _seeded_student(db_session).id)
    _seed_turn(db_session, session, "q1", feedback="helpful")
    _seed_turn(db_session, session, "q2", feedback="helpful")
    _seed_turn(db_session, session, "q3", feedback="not_helpful")

    quality = client.get(_url(class_id), headers=_trainer_headers(client)).json()["answer_quality"]

    # 2/3 rounds to exactly 3 decimals — an unrounded 0.6666... must fail.
    assert quality["helpful_rate"] == 0.667


def test_answer_quality_ignores_user_messages(
    client: TestClient, db_session: Session, class_id: uuid.UUID
) -> None:
    """Only ASSISTANT rows carry feedback; USER rows must never be counted."""
    session = _session_for(db_session, class_id, _seeded_student(db_session).id)
    _seed_turn(db_session, session, "q1", feedback="helpful")

    quality = client.get(_url(class_id), headers=_trainer_headers(client)).json()["answer_quality"]

    # One turn -> one answer, not two.
    assert quality["helpful"] + quality["not_helpful"] + quality["no_feedback"] == 1


# ============================================================================
# Isolation
# ============================================================================


def test_analytics_does_not_leak_other_class(
    client: TestClient, db_session: Session, class_id: uuid.UUID
) -> None:
    trainer = db_session.query(User).filter(User.email == TRAINER_EMAIL).first()
    assert trainer is not None
    other_class = Class(
        trainer_id=trainer.id,
        code="CS101-B",
        name="Class B",
        semester="1",
        academic_year="2026-2027",
    )
    db_session.add(other_class)
    db_session.commit()

    other_session = _session_for(db_session, other_class.id, _seeded_student(db_session).id)
    _seed_turn(db_session, other_session, "how do pointers work", feedback="helpful")

    body = client.get(_url(class_id), headers=_trainer_headers(client)).json()

    assert body["totals"]["questions"] == 0
    assert body["totals"]["answers"] == 0
    assert body["is_empty"] is True


# ============================================================================
# Response shape
# ============================================================================


def test_response_has_no_removed_blocks(
    client: TestClient, db_session: Session, class_id: uuid.UUID
) -> None:
    """Top topics and suggestions were removed from the contract on 2026-11-23."""
    session = _session_for(db_session, class_id, _seeded_student(db_session).id)
    _seed_turn(db_session, session, "how do pointers work", feedback="helpful")

    body = client.get(_url(class_id), headers=_trainer_headers(client)).json()

    assert set(body) == {
        "class_id",
        "generated_at",
        "window",
        "is_empty",
        "totals",
        "questions_over_time",
        "answer_quality",
    }
    assert "by_topic" not in body["answer_quality"]
    assert analytics_service.ALLOWED_DAYS == (7, 30, 90)
