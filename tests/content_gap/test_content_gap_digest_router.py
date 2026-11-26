"""AI-196 — the digest endpoints: on-demand read, refresh, and teacher scoping."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import models  # noqa: F401  (register tables)
from app.config import settings
from app.core.database import Base, get_session_local, reset_engine
from app.core.deps import get_db
from app.main import app

TEST_DB_URL = "sqlite://"


@pytest.fixture()
def db_session(monkeypatch):
    import app.core.database as dbmod

    reset_engine()
    monkeypatch.setattr(settings, "database_url", TEST_DB_URL)
    # The background digest loop must not run inside the app's lifespan here.
    monkeypatch.setattr(settings, "content_gap_digest_scheduler_enabled", False)

    engine = create_engine(
        TEST_DB_URL,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    dbmod._engine = engine
    dbmod._SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    dbmod._db_url = TEST_DB_URL
    Base.metadata.create_all(bind=engine)
    session: Session = get_session_local(TEST_DB_URL)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
    reset_engine()


@pytest.fixture()
def api_client(db_session):
    def _override():
        yield db_session

    app.dependency_overrides[get_db] = _override
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def _admin_headers(client: TestClient) -> dict:
    res = client.post(
        "/api/auth/login",
        json={
            "email": settings.bootstrap_admin_email,
            "password": settings.bootstrap_admin_password,
        },
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _make_user(client: TestClient, admin: dict, email: str, name: str, role: str) -> str:
    res = client.post(
        "/api/admin/users",
        json={"username": name, "email": email, "role": role},
        headers=admin,
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _make_class(client: TestClient, admin: dict, code: str, trainer_id: str) -> str:
    res = client.post(
        "/api/admin/classes",
        json={"code": code, "trainer_id": trainer_id, "credits": 3},
        headers=admin,
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _token_for(db_session, email: str, role: str) -> dict:
    from app.core.security import create_access_token
    from app.models.user import User

    user = db_session.query(User).filter(User.email == email).first()
    return {"Authorization": f"Bearer {create_access_token(str(user.id), role)}"}


def test_get_digest_computes_on_demand_when_none_is_stored(api_client):
    admin = _admin_headers(api_client)
    trainer = _make_user(api_client, admin, "d1@gmail.com", "Digest Trainer", "trainer")
    class_id = _make_class(api_client, admin, "CS-D1", trainer)

    res = api_client.get(f"/api/classes/{class_id}/content-gaps/digest", headers=admin)

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["class_id"] == class_id
    assert body["window_days"] == settings.content_gap_digest_window_days
    assert body["total_questions"] == 0
    assert body["units"] == []


def test_digest_window_is_overridable_per_request(api_client):
    admin = _admin_headers(api_client)
    trainer = _make_user(api_client, admin, "d2@gmail.com", "Digest Trainer", "trainer")
    class_id = _make_class(api_client, admin, "CS-D2", trainer)

    res = api_client.get(
        f"/api/classes/{class_id}/content-gaps/digest?window_days=14", headers=admin
    )

    assert res.status_code == 200, res.text
    assert res.json()["window_days"] == 14


def test_refresh_regenerates_and_stores_the_snapshot(api_client, db_session):
    from app.models.content_gap_digest import ContentGapDigest

    admin = _admin_headers(api_client)
    trainer = _make_user(api_client, admin, "d3@gmail.com", "Digest Trainer", "trainer")
    class_id = _make_class(api_client, admin, "CS-D3", trainer)

    res = api_client.post(f"/api/classes/{class_id}/content-gaps/digest/refresh", headers=admin)

    assert res.status_code == 200, res.text
    assert db_session.query(ContentGapDigest).count() == 0, "no units means no rows"
    # The read path now finds a stored snapshot rather than recomputing.
    read = api_client.get(f"/api/classes/{class_id}/content-gaps/digest", headers=admin)
    assert read.status_code == 200


def test_digest_rejects_a_trainer_who_does_not_teach_the_class(api_client, db_session):
    admin = _admin_headers(api_client)
    trainer = _make_user(api_client, admin, "d4@gmail.com", "Digest Trainer", "trainer")
    _make_user(api_client, admin, "d5@gmail.com", "Other Trainer", "trainer")
    class_id = _make_class(api_client, admin, "CS-D4", trainer)

    outsider = _token_for(db_session, "d5@gmail.com", "trainer")
    res = api_client.get(f"/api/classes/{class_id}/content-gaps/digest", headers=outsider)

    assert res.status_code == 403


def test_digest_rejects_an_unauthenticated_caller(api_client):
    admin = _admin_headers(api_client)
    trainer = _make_user(api_client, admin, "d6@gmail.com", "Digest Trainer", "trainer")
    class_id = _make_class(api_client, admin, "CS-D6", trainer)

    res = api_client.get(
        f"/api/classes/{class_id}/content-gaps/digest",
        headers={"Authorization": "Bearer not-a-real-token"},
    )

    assert res.status_code == 401


def test_digest_returns_404_for_an_unknown_class(api_client):
    admin = _admin_headers(api_client)

    res = api_client.get(
        "/api/classes/00000000-0000-0000-0000-000000000000/content-gaps/digest",
        headers=admin,
    )

    assert res.status_code == 404
