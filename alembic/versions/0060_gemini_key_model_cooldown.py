"""Isolate Gemini key cooldowns by (key, model, limit_type).

Revision ID: 0060_gemini_key_model_cooldown
Revises: 0059_content_gap_digest
Create Date: 2026-11-26

Clears legacy global cooldowns only when the stored provider error identifies
an embedding request. Other global cooldowns remain in force.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision = "0060_gemini_key_model_cooldown"
down_revision = "0059_content_gap_digest"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "gemini_key_model_cooldown",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("key_id", sa.Uuid(), nullable=False),
        sa.Column("model_id", sa.String(length=120), nullable=False),
        sa.Column("limit_type", sa.String(length=40), nullable=False),
        sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=False, server_default=""),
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
        sa.ForeignKeyConstraint(["key_id"], ["gemini_api_key.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "key_id",
            "model_id",
            "limit_type",
            name="uq_gemini_key_model_cooldown_key_model_limit",
        ),
    )
    op.create_index(
        "ix_gemini_key_model_cooldown_key_id",
        "gemini_key_model_cooldown",
        ["key_id"],
    )
    op.create_index(
        "ix_gemini_key_model_cooldown_model_id",
        "gemini_key_model_cooldown",
        ["model_id"],
    )

    # Older embedding failures used the key-wide cooldown. Clear only those
    # rows so chat can use the project while new embedding failures are
    # recorded in the model-scoped table. Preserve chat and project-wide errors.
    op.execute(
        sa.text(
            "UPDATE gemini_api_key "
            "SET cooldown_until = NULL, last_error = '' "
            "WHERE status = 'active' AND cooldown_until IS NOT NULL "
            "AND (lower(last_error) LIKE '%embedding%' "
            "OR lower(last_error) LIKE '%embed_content%')"
        )
    )


def downgrade() -> None:
    op.drop_index("ix_gemini_key_model_cooldown_model_id", table_name="gemini_key_model_cooldown")
    op.drop_index("ix_gemini_key_model_cooldown_key_id", table_name="gemini_key_model_cooldown")
    op.drop_table("gemini_key_model_cooldown")
