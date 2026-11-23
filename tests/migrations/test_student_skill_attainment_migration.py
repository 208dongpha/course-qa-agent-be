"""Exercise the AI-205 student_skill_attainment migration."""

import uuid
from datetime import UTC, datetime

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError

from alembic import command

PRE_MIGRATION_DDL = (
    'CREATE TABLE "user" (id CHAR(32) PRIMARY KEY)',
    'CREATE TABLE "class" (id CHAR(32) PRIMARY KEY)',
    'CREATE TABLE "skill" (id CHAR(32) PRIMARY KEY)',
    'CREATE TABLE "quiz_attempt" (id CHAR(32) PRIMARY KEY)',
)


@pytest.fixture()
def migrated_engine(tmp_path):
    test_db = tmp_path / "skill_attainment.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{test_db}")

    engine = create_engine(f"sqlite:///{test_db}")

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    with engine.begin() as conn:
        for ddl in PRE_MIGRATION_DDL:
            conn.execute(text(ddl))

    command.stamp(cfg, "0056_sync_skill_levels")
    command.upgrade(cfg, "0057_student_skill_attainment")
    yield engine, cfg
    engine.dispose()


def _hex(value) -> str | None:
    if value is None:
        return None
    return value.hex if isinstance(value, uuid.UUID) else value


def _insert_parent(engine, table: str, value: uuid.UUID) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(f'INSERT INTO "{table}" (id) VALUES (:id)'),
            {"id": value.hex},
        )


def _insert(
    engine,
    *,
    student_id=None,
    skill_id=None,
    level="BASIC",
    attempt_id=None,
    class_id=None,
):
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO student_skill_attainment"
                " (id, student_id, skill_id, level, attempt_id, class_id, attained_at)"
                " VALUES (:id, :student, :skill, :level, :attempt, :class_id, :attained_at)"
            ),
            {
                "id": uuid.uuid4().hex,
                "student": _hex(student_id) or uuid.uuid4().hex,
                "skill": _hex(skill_id) or uuid.uuid4().hex,
                "level": level,
                "attempt": _hex(attempt_id),
                "class_id": _hex(class_id),
                "attained_at": datetime.now(UTC).isoformat(),
            },
        )


def test_upgrade_creates_the_attainment_table(migrated_engine):
    engine, _ = migrated_engine
    columns = {
        column["name"] for column in inspect(engine).get_columns("student_skill_attainment")
    }
    assert {
        "id",
        "student_id",
        "skill_id",
        "level",
        "attempt_id",
        "class_id",
        "attained_at",
    } <= columns


def test_unique_student_skill_is_enforced(migrated_engine):
    engine, _ = migrated_engine
    student_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    _insert_parent(engine, "user", student_id)
    _insert_parent(engine, "skill", skill_id)
    _insert(engine, student_id=student_id, skill_id=skill_id)

    with pytest.raises(IntegrityError):
        _insert(engine, student_id=student_id, skill_id=skill_id, level="EXPERT")


def test_only_attained_levels_are_accepted(migrated_engine):
    engine, _ = migrated_engine
    student_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    _insert_parent(engine, "user", student_id)
    _insert_parent(engine, "skill", skill_id)

    with pytest.raises(IntegrityError):
        _insert(engine, student_id=student_id, skill_id=skill_id, level="NONE")


def test_evidence_must_reference_an_existing_attempt(migrated_engine):
    engine, _ = migrated_engine
    student_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    _insert_parent(engine, "user", student_id)
    _insert_parent(engine, "skill", skill_id)

    with pytest.raises(IntegrityError):
        _insert(
            engine,
            student_id=student_id,
            skill_id=skill_id,
            attempt_id=uuid.uuid4(),
        )


def test_downgrade_drops_the_table(migrated_engine):
    engine, cfg = migrated_engine

    command.downgrade(cfg, "0056_sync_skill_levels")

    assert "student_skill_attainment" not in inspect(engine).get_table_names()
