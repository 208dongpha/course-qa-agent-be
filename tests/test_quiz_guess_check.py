"""Tests for the AI-206 answer-cue checks on generated quiz items."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.quiz_guess_check import (
    GUESS_FLAG,
    LENGTH_FLAG,
    answer_cue_flags,
    guess_correct_option,
    measure_guess_rate,
    measure_option_balance,
)

PROMPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "app"
    / "config"
    / "prompts"
    / "question_bank_generation.yaml"
)


def _item(**overrides):
    item = {
        "question_type": "SINGLE_CHOICE",
        "question": "Which statement exits the innermost loop before its condition becomes false?",
        "options": [
            {"option_label": "A", "option_text": "The break statement", "is_correct": True},
            {"option_label": "B", "option_text": "The continue statement", "is_correct": False},
            {"option_label": "C", "option_text": "The return statement", "is_correct": False},
            {"option_label": "D", "option_text": "The pass statement", "is_correct": False},
        ],
    }
    item.update(overrides)
    return item


class _StubModel:
    """Stands in for the chat model; records the prompt it was given."""

    def __init__(self, reply: str):
        self.reply = reply
        self.prompts: list[str] = []

    def invoke(self, prompt):
        self.prompts.append(prompt)
        return type("Response", (), {"content": self.reply})()


class _BoomModel:
    def invoke(self, prompt):
        raise RuntimeError("model unavailable")


# ---------------------------------------------------------------------------
# Prompt contract (AC-01, AC-02)
# ---------------------------------------------------------------------------


def test_prompt_forbids_answer_revealing_tells():
    text = PROMPT_PATH.read_text(encoding="utf-8")
    assert "No answer-revealing tells" in text
    assert "only one carrying a number" in text
    assert "trivially eliminable" in text


def test_prompt_requires_matched_option_length_and_tone():
    text = PROMPT_PATH.read_text(encoding="utf-8")
    assert "comparable length and specificity" in text
    assert "same grammatical shape" in text


# ---------------------------------------------------------------------------
# Deterministic length check (AC-03)
# ---------------------------------------------------------------------------


def test_balanced_options_are_not_flagged():
    balance = measure_option_balance(_item())
    assert balance is not None
    assert balance.cue is False
    assert answer_cue_flags(_item()) == []


def test_longer_correct_option_is_flagged():
    item = _item(
        options=[
            {
                "option_label": "A",
                "option_text": "The break statement, which exits the innermost loop early",
                "is_correct": True,
            },
            {"option_label": "B", "option_text": "continue", "is_correct": False},
            {"option_label": "C", "option_text": "return", "is_correct": False},
            {"option_label": "D", "option_text": "pass", "is_correct": False},
        ]
    )
    balance = measure_option_balance(item)
    assert balance is not None and balance.cue is True
    assert "gives the answer away" in balance.reason
    assert answer_cue_flags(item) == [LENGTH_FLAG]


def test_fill_in_blank_has_no_option_balance():
    assert measure_option_balance({"question_type": "FILL_IN_BLANK", "options": []}) is None


# ---------------------------------------------------------------------------
# Blind guess check (AC-04)
# ---------------------------------------------------------------------------


def test_guess_prompt_never_contains_the_answer_key():
    model = _StubModel("A")
    item = _item(explanation="break leaves the loop immediately, so A is right")
    guess_correct_option(item, model)
    prompt = model.prompts[0]
    assert "is_correct" not in prompt
    assert "correct_answers" not in prompt
    assert item["explanation"] not in prompt
    assert "The break statement" in prompt


def test_guess_label_is_parsed_from_prose():
    assert guess_correct_option(_item(), _StubModel("The answer is B.")) == "B"
    assert guess_correct_option(_item(), _StubModel("b")) == "B"


def test_unparseable_guess_returns_none():
    assert guess_correct_option(_item(), _StubModel("I am not sure.")) is None


def test_guessed_items_are_flagged_for_review():
    report = measure_guess_rate([_item(), _item()], _StubModel("A"))
    assert report.checked == 2
    assert report.guessed == 2
    assert report.guess_rate == 1.0
    assert report.flagged_indices == [0, 1]
    assert GUESS_FLAG == "ANSWER_GUESSABLE"


def test_wrong_guesses_are_not_flagged():
    report = measure_guess_rate([_item()], _StubModel("C"))
    assert report.checked == 1
    assert report.guessed == 0
    assert report.flagged_indices == []


def test_model_failure_is_recorded_not_raised():
    report = measure_guess_rate([_item()], _BoomModel())
    assert report.checked == 0
    assert report.errors and "model unavailable" in report.errors[0]


def test_guess_rate_is_reported_for_the_batch():
    class _Mixed:
        def __init__(self):
            self.calls = 0

        def invoke(self, prompt):
            self.calls += 1
            return type("Response", (), {"content": "A" if self.calls == 1 else "D"})()

    report = measure_guess_rate([_item(), _item()], _Mixed())
    assert report.checked == 2
    assert report.guessed == 1
    assert report.guess_rate == pytest.approx(0.5)
    assert report.as_dict()["guess_rate"] == 0.5
