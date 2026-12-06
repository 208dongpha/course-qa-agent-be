"""Add optional category column to ticket table.

Revision ID: 0062_ticket_category
Revises: 0061_merge_quiz_gemini
Create Date: 2026-11-28 18:15:00.000000

"""

import sqlalchemy as sa
from alembic import op

revision = "0062_ticket_category"
down_revision = "0061_merge_quiz_gemini"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ticket", sa.Column("category", sa.String(100), nullable=True))


def downgrade() -> None:
    op.drop_column("ticket", "category")
