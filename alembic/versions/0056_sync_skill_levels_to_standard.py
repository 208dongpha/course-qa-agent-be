"""Sync skill rubric levels, quiz question difficulties, and bank questions to standard.

NOVICE -> NO_EXPERIENCE
BEGINNER -> BASIC
COMPETENT -> INTERMEDIATE
PROFICIENT -> ADVANCED
MASTER -> EXPERT

Revision ID: 0056_sync_skill_levels
Revises: 0055_chat_cursor_pagination
Create Date: 2026-11-21
"""

from alembic import op

revision = "0056_sync_skill_levels"
down_revision = "0055_chat_cursor_pagination"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    is_sqlite = bind.dialect.name == "sqlite"

    if not is_sqlite:
        op.execute("ALTER TABLE skill_level_rubric DROP CONSTRAINT IF EXISTS ck_skill_level_rubric_level;")
        op.execute("ALTER TABLE quiz_question DROP CONSTRAINT IF EXISTS ck_quiz_question_difficulty;")
        op.execute("ALTER TABLE bank_question DROP CONSTRAINT IF EXISTS ck_bank_question_difficulty;")

    # 1. Update skill_level_rubric
    op.execute("""
        UPDATE skill_level_rubric SET level = 'NO_EXPERIENCE' WHERE level IN ('NOVICE', 'REMEMBER');
        UPDATE skill_level_rubric SET level = 'BASIC' WHERE level IN ('BEGINNER', 'UNDERSTAND');
        UPDATE skill_level_rubric SET level = 'INTERMEDIATE' WHERE level IN ('COMPETENT', 'APPLY');
        UPDATE skill_level_rubric SET level = 'ADVANCED' WHERE level = 'PROFICIENT';
        UPDATE skill_level_rubric SET level = 'EXPERT' WHERE level = 'MASTER';
    """)

    # 2. Update quiz_question
    op.execute("""
        UPDATE quiz_question SET difficulty = 'NO_EXPERIENCE' WHERE difficulty IN ('NOVICE', 'REMEMBER');
        UPDATE quiz_question SET difficulty = 'BASIC' WHERE difficulty IN ('BEGINNER', 'UNDERSTAND');
        UPDATE quiz_question SET difficulty = 'INTERMEDIATE' WHERE difficulty IN ('COMPETENT', 'APPLY');
        UPDATE quiz_question SET difficulty = 'ADVANCED' WHERE difficulty = 'PROFICIENT';
        UPDATE quiz_question SET difficulty = 'EXPERT' WHERE difficulty = 'MASTER';
    """)

    # 3. Update bank_question
    op.execute("""
        UPDATE bank_question SET difficulty = 'NO_EXPERIENCE' WHERE difficulty IN ('NOVICE', 'REMEMBER');
        UPDATE bank_question SET difficulty = 'BASIC' WHERE difficulty IN ('BEGINNER', 'UNDERSTAND');
        UPDATE bank_question SET difficulty = 'INTERMEDIATE' WHERE difficulty IN ('COMPETENT', 'APPLY');
        UPDATE bank_question SET difficulty = 'ADVANCED' WHERE difficulty = 'PROFICIENT';
        UPDATE bank_question SET difficulty = 'EXPERT' WHERE difficulty = 'MASTER';
    """)

    if not is_sqlite:
        op.execute("""
            ALTER TABLE skill_level_rubric ADD CONSTRAINT ck_skill_level_rubric_level
            CHECK (level IN ('NO_EXPERIENCE', 'BASIC', 'INTERMEDIATE', 'ADVANCED', 'EXPERT', 'NOVICE', 'BEGINNER', 'COMPETENT', 'PROFICIENT', 'MASTER'));
        """)
        op.execute("""
            ALTER TABLE quiz_question ADD CONSTRAINT ck_quiz_question_difficulty
            CHECK (difficulty IN ('NO_EXPERIENCE', 'BASIC', 'INTERMEDIATE', 'ADVANCED', 'EXPERT', 'NOVICE', 'BEGINNER', 'COMPETENT', 'PROFICIENT', 'MASTER', 'REMEMBER', 'UNDERSTAND', 'APPLY'));
        """)
        op.execute("""
            ALTER TABLE bank_question ADD CONSTRAINT ck_bank_question_difficulty
            CHECK (difficulty IN ('NO_EXPERIENCE', 'BASIC', 'INTERMEDIATE', 'ADVANCED', 'EXPERT', 'NOVICE', 'BEGINNER', 'COMPETENT', 'PROFICIENT', 'MASTER', 'REMEMBER', 'UNDERSTAND', 'APPLY'));
        """)


def downgrade() -> None:
    bind = op.get_bind()
    is_sqlite = bind.dialect.name == "sqlite"

    if not is_sqlite:
        op.execute("ALTER TABLE skill_level_rubric DROP CONSTRAINT IF EXISTS ck_skill_level_rubric_level;")
        op.execute("ALTER TABLE quiz_question DROP CONSTRAINT IF EXISTS ck_quiz_question_difficulty;")
        op.execute("ALTER TABLE bank_question DROP CONSTRAINT IF EXISTS ck_bank_question_difficulty;")

    op.execute("""
        UPDATE skill_level_rubric SET level = 'NOVICE' WHERE level = 'NO_EXPERIENCE';
        UPDATE skill_level_rubric SET level = 'BEGINNER' WHERE level = 'BASIC';
        UPDATE skill_level_rubric SET level = 'COMPETENT' WHERE level = 'INTERMEDIATE';
        UPDATE skill_level_rubric SET level = 'PROFICIENT' WHERE level = 'ADVANCED';
        UPDATE skill_level_rubric SET level = 'MASTER' WHERE level = 'EXPERT';
    """)

    op.execute("""
        UPDATE quiz_question SET difficulty = 'NOVICE' WHERE difficulty = 'NO_EXPERIENCE';
        UPDATE quiz_question SET difficulty = 'BEGINNER' WHERE difficulty = 'BASIC';
        UPDATE quiz_question SET difficulty = 'COMPETENT' WHERE difficulty = 'INTERMEDIATE';
        UPDATE quiz_question SET difficulty = 'PROFICIENT' WHERE difficulty = 'ADVANCED';
        UPDATE quiz_question SET difficulty = 'MASTER' WHERE difficulty = 'EXPERT';
    """)

    op.execute("""
        UPDATE bank_question SET difficulty = 'NOVICE' WHERE difficulty = 'NO_EXPERIENCE';
        UPDATE bank_question SET difficulty = 'BEGINNER' WHERE difficulty = 'BASIC';
        UPDATE bank_question SET difficulty = 'COMPETENT' WHERE difficulty = 'INTERMEDIATE';
        UPDATE bank_question SET difficulty = 'PROFICIENT' WHERE difficulty = 'ADVANCED';
        UPDATE bank_question SET difficulty = 'MASTER' WHERE difficulty = 'EXPERT';
    """)

    if not is_sqlite:
        op.execute("""
            ALTER TABLE skill_level_rubric ADD CONSTRAINT ck_skill_level_rubric_level
            CHECK (level IN ('NOVICE', 'BEGINNER', 'COMPETENT', 'PROFICIENT', 'MASTER'));
        """)
        op.execute("""
            ALTER TABLE quiz_question ADD CONSTRAINT ck_quiz_question_difficulty
            CHECK (difficulty IN ('NOVICE', 'BEGINNER', 'COMPETENT', 'PROFICIENT', 'MASTER', 'REMEMBER', 'UNDERSTAND', 'APPLY'));
        """)
        op.execute("""
            ALTER TABLE bank_question ADD CONSTRAINT ck_bank_question_difficulty
            CHECK (difficulty IN ('NOVICE', 'BEGINNER', 'COMPETENT', 'PROFICIENT', 'MASTER', 'REMEMBER', 'UNDERSTAND', 'APPLY'));
        """)
