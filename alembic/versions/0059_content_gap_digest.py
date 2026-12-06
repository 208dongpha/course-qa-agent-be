"""Store weekly Content Gap digests aggregated per syllabus unit (AI-196).

Revision ID: 0059_content_gap_digest
Revises: 0058_class_skill_is_starred
Create Date: 2026-11-26

One row per (class, window_end, unit_number). Only counts are stored: no
question text and no student identity, so the digest can be read by any teacher
of the class without exposing an individual student's questions.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision = "0059_content_gap_digest"
down_revision = "0058_class_skill_is_starred"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "content_gap_digest",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("class_id", sa.Uuid(), nullable=False),
        sa.Column("unit_number", sa.Integer(), nullable=True),
        sa.Column("unit_title", sa.String(length=255), nullable=False),
        sa.Column("window_end", sa.Date(), nullable=False),
        sa.Column("window_days", sa.Integer(), nullable=False),
        sa.Column("question_count", sa.Integer(), nullable=False),
        sa.Column("distinct_students", sa.Integer(), nullable=False),
        sa.Column("web_fallback_count", sa.Integer(), nullable=False),
        sa.Column("previous_question_count", sa.Integer(), nullable=False),
        sa.Column("previous_distinct_students", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["class_id"], ["class.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "class_id",
            "window_end",
            "unit_number",
            name="uq_content_gap_digest_class_window_unit",
        ),
    )
    op.create_index("ix_content_gap_digest_class_id", "content_gap_digest", ["class_id"])
    op.create_index("ix_content_gap_digest_window_end", "content_gap_digest", ["window_end"])


def downgrade() -> None:
    op.drop_index("ix_content_gap_digest_window_end", table_name="content_gap_digest")
    op.drop_index("ix_content_gap_digest_class_id", table_name="content_gap_digest")
    op.drop_table("content_gap_digest")
