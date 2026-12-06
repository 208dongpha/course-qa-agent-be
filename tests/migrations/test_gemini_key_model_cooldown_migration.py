"""Keep legacy embedding cooldown cleanup scoped to embedding failures."""

import importlib.util
import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_model_cooldown_migration_only_clears_active_embedding_cooldowns():
    migration_path = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "0060_gemini_key_model_cooldown.py"
    )
    spec = importlib.util.spec_from_file_location("gemini_model_cooldown_migration", migration_path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE gemini_api_key ("
            "id CHAR(32) PRIMARY KEY, status VARCHAR(20), cooldown_until DATETIME, last_error TEXT)"
        )
        ids = [uuid.uuid4().hex for _ in range(3)]
        connection.execute(
            sa.text(
                "INSERT INTO gemini_api_key (id, status, cooldown_until, last_error) "
                "VALUES (:id, :status, :until, :error)"
            ),
            [
                {"id": ids[0], "status": "active", "until": "2026-11-27", "error": "Error embedding content: quota exceeded"},
                {"id": ids[1], "status": "active", "until": "2026-11-27", "error": "Chat model quota exceeded"},
                {"id": ids[2], "status": "paused", "until": "2026-11-27", "error": "Error embedding content: quota exceeded"},
            ],
        )

        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

        rows = connection.execute(
            sa.text("SELECT id, cooldown_until, last_error FROM gemini_api_key ORDER BY id")
        ).all()
        by_id = {row.id: row for row in rows}
        assert by_id[ids[0]].cooldown_until is None
        assert by_id[ids[0]].last_error == ""
        assert by_id[ids[1]].cooldown_until is not None
        assert by_id[ids[1]].last_error == "Chat model quota exceeded"
        assert by_id[ids[2]].cooldown_until is not None
    engine.dispose()
