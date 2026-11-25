"""Persist the highest attained skill level per student (AI-205).

Additive migration only: the table starts empty. Existing graded attempts are
not backfilled here; the grading hook records every attempt graded from now on
(including lazy grading of attempts that were submitted but never graded).

Revision ID: 0057_student_skill_attainment
Revises: 0056_sync_skill_levels
Create Date: 2026-11-23
"""

import sqlalchemy as sa

from alembic import op

revision = "0057_student_skill_attainment"
down_revision = "0056_sync_skill_levels"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "student_skill_attainment",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "student_id",
            sa.Uuid(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "skill_id",
            sa.Uuid(),
            sa.ForeignKey("skill.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("level", sa.String(20), nullable=False),
        sa.Column(
            "attempt_id",
            sa.Uuid(),
            sa.ForeignKey("quiz_attempt.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "class_id",
            sa.Uuid(),
            sa.ForeignKey("class.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("attained_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "student_id", "skill_id", name="uq_student_skill_attainment"
        ),
        sa.CheckConstraint(
            "level IN ('NO_EXPERIENCE', 'BASIC', 'INTERMEDIATE', 'ADVANCED', 'EXPERT')",
            name="ck_student_skill_attainment_level",
        ),
    )
    op.create_index(
        "ix_student_skill_attainment_student_id",
        "student_skill_attainment",
        ["student_id"],
    )
    op.create_index(
        "ix_student_skill_attainment_skill_id",
        "student_skill_attainment",
        ["skill_id"],
    )
    op.create_index(
        "ix_student_skill_attainment_attempt_id",
        "student_skill_attainment",
        ["attempt_id"],
    )
    op.create_index(
        "ix_student_skill_attainment_class_id",
        "student_skill_attainment",
        ["class_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_student_skill_attainment_class_id",
        table_name="student_skill_attainment",
    )
    op.drop_index(
        "ix_student_skill_attainment_attempt_id",
        table_name="student_skill_attainment",
    )
    op.drop_index(
        "ix_student_skill_attainment_skill_id",
        table_name="student_skill_attainment",
    )
    op.drop_index(
        "ix_student_skill_attainment_student_id",
        table_name="student_skill_attainment",
    )
    op.drop_table("student_skill_attainment")
