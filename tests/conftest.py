"""PostgreSQL integration fixtures for behavior that SQLite cannot exercise."""

import os
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema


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
