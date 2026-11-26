"""Shared test fixtures.

PostgreSQL integration fixtures for behavior that SQLite cannot exercise, plus
the deterministic bootstrap-admin fixture that keeps tests independent of a
developer's personal ``.env`` overrides.
"""

import os
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from app.config import settings
from app.core.seed import INITIAL_USERS

_SEEDED_ADMIN = next(user for user in INITIAL_USERS if user["role"] == "ADMIN")


@pytest.fixture()
def postgres_engine():
    """Run each integration test in its own schema on TEST_POSTGRES_URL."""
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set TEST_POSTGRES_URL to run PostgreSQL integration tests")
    schema = f"qa_test_{uuid.uuid4().hex}"
    admin = create_engine(url)
    scoped_url = make_url(url).update_query_dict(
        {"options": f"-csearch_path={schema}", "application_name": schema}
    )
    engine = create_engine(scoped_url)
    try:
        with admin.begin() as conn:
            conn.execute(CreateSchema(schema))
        try:
            yield engine
        finally:
            engine.dispose()
            with admin.begin() as conn:
                conn.execute(DropSchema(schema, cascade=True))
    finally:
        admin.dispose()


@pytest.fixture(autouse=True)
def deterministic_bootstrap_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep test logins independent of personal bootstrap-admin overrides."""

    monkeypatch.setattr(settings, "bootstrap_admin_email", _SEEDED_ADMIN["email"])
    monkeypatch.setattr(settings, "bootstrap_admin_password", _SEEDED_ADMIN["password"])
