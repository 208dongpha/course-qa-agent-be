"""Add is_starred column to class_skill.

Revision ID: 0058_class_skill_is_starred
Revises: 0057_student_skill_attainment
Create Date: 2026-11-25
"""

import sqlalchemy as sa

from alembic import op

revision = "0058_class_skill_is_starred"
down_revision = "0057_student_skill_attainment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    is_sqlite = bind.dialect.name == "sqlite"

    if not is_sqlite:
        op.execute("ALTER TABLE class_skill ADD COLUMN IF NOT EXISTS is_starred BOOLEAN NOT NULL DEFAULT FALSE;")
    else:
        with op.batch_alter_table("class_skill") as batch_op:
            batch_op.add_column(
                sa.Column("is_starred", sa.Boolean(), nullable=False, server_default="0")
            )


def downgrade() -> None:
    with op.batch_alter_table("class_skill") as batch_op:
        batch_op.drop_column("is_starred")
