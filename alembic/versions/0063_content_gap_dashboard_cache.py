"""Add persistent content_gap_dashboard_cache table.

Revision ID: 0063_content_gap_dashboard_cache
Revises: 0062_ticket_category
Create Date: 2026-12-02 14:35:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "0063_content_gap_dashboard_cache"
down_revision = "0062_ticket_category"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_gap_dashboard_cache",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("class_id", sa.Uuid(), nullable=False),
        sa.Column("window_days", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("fingerprint", sa.String(length=128), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["class_id"], ["class.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "class_id",
            "window_days",
            name="uq_content_gap_dashboard_cache_class_window",
        ),
    )
    op.create_index(
        "ix_content_gap_dashboard_cache_class_id",
        "content_gap_dashboard_cache",
        ["class_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_content_gap_dashboard_cache_class_id",
        table_name="content_gap_dashboard_cache",
    )
    op.drop_table("content_gap_dashboard_cache")
