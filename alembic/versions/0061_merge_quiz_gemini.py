"""Merge the quiz difficulty and Gemini cooldown migration heads.

Revision ID: 0061_merge_quiz_gemini
Revises: 0060_analyze_difficulty, 0060_gemini_key_model_cooldown
Create Date: 2026-11-26 16:39:46.342335

"""


revision = "0061_merge_quiz_gemini"
down_revision = ("0060_analyze_difficulty", "0060_gemini_key_model_cooldown")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
