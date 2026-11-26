"""Add ANALYZE to the bank and quiz question difficulty constraints (AI-206).

Revision ID: 0060_analyze_difficulty
Revises: 0059_content_gap_digest
Create Date: 2026-11-26

0056 rebuilt both constraints from a hardcoded list that omitted ANALYZE, while
the models and the generation prompt both use the four Bloom levels REMEMBER,
UNDERSTAND, APPLY and ANALYZE. Any generated ADVANCED or EXPERT question was
therefore rejected by the database and the whole generation request failed with
a PendingRollbackError.
"""

from collections.abc import Sequence

from alembic import op

revision = "0060_analyze_difficulty"
down_revision = "0059_content_gap_digest"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

LEVELS = (
    "REMEMBER",
    "UNDERSTAND",
    "APPLY",
    "ANALYZE",
    "NO_EXPERIENCE",
    "BASIC",
    "INTERMEDIATE",
    "ADVANCED",
    "EXPERT",
    "NOVICE",
    "BEGINNER",
    "COMPETENT",
    "PROFICIENT",
    "MASTER",
)
LEVELS_SQL = ", ".join(f"'{level}'" for level in LEVELS)

# 0056's list, kept verbatim so the downgrade restores the exact prior state.
PREVIOUS_LEVELS_SQL = (
    "'NO_EXPERIENCE', 'BASIC', 'INTERMEDIATE', 'ADVANCED', 'EXPERT', 'NOVICE', "
    "'BEGINNER', 'COMPETENT', 'PROFICIENT', 'MASTER', 'REMEMBER', 'UNDERSTAND', 'APPLY'"
)


def _replace_difficulty_constraint(table: str, levels_sql: str) -> None:
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS ck_{table}_difficulty;")
    op.execute(
        f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_difficulty "
        f"CHECK (difficulty IN ({levels_sql}));"
    )


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        return
    _replace_difficulty_constraint("bank_question", LEVELS_SQL)
    _replace_difficulty_constraint("quiz_question", LEVELS_SQL)


def downgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        return
    _replace_difficulty_constraint("bank_question", PREVIOUS_LEVELS_SQL)
    _replace_difficulty_constraint("quiz_question", PREVIOUS_LEVELS_SQL)
