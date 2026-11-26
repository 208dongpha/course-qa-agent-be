"""Tests for the AI-206 answer-cue checks on generated quiz items."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.quiz_guess_check import (
    GUESS_FLAG,
    LENGTH_FLAG,
    answer_cue_flags,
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


def _verdicts(**by_position: tuple[bool, str]) -> str:
    return json.dumps(
        {
            str(position): {"leaks": leaks, "reason": reason}
            for position, (leaks, reason) in by_position.items()
        }
    )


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
# Batched leak review (AC-04)
# ---------------------------------------------------------------------------


def test_review_prompt_never_contains_the_answer_key():
    model = _StubModel(_verdicts(**{"0": (False, "")}))
    item = _item(explanation="break leaves the loop immediately, so A is right")
    measure_guess_rate([item], model)

    prompt = model.prompts[0]
    assert "is_correct" not in prompt
    assert "correct_answers" not in prompt
    assert item["explanation"] not in prompt
    assert "The break statement" in prompt


def test_whole_batch_is_reviewed_in_one_call():
    model = _StubModel(_verdicts(**{"0": (False, ""), "1": (False, "")}))
    measure_guess_rate([_item(), _item()], model)

    assert len(model.prompts) == 1
    assert "[0]" in model.prompts[0] and "[1]" in model.prompts[0]


def test_leaking_items_are_flagged_with_the_reviewer_reason():
    model = _StubModel(
        _verdicts(
            **{
                "0": (True, "correct option is the only textbook definition"),
                "1": (False, ""),
            }
        )
    )
    report = measure_guess_rate([_item(), _item()], model)

    assert report.checked == 2
    assert report.guessed == 1
    assert report.flagged_indices == [0]
    assert "only textbook definition" in report.flagged[0]
    assert GUESS_FLAG == "ANSWER_GUESSABLE"


def test_vague_leak_verdict_without_a_reason_is_not_flagged():
    report = measure_guess_rate([_item()], _StubModel(_verdicts(**{"0": (True, "")})))

    assert report.checked == 1
    assert report.guessed == 0
    assert report.flagged_indices == []


def test_model_failure_is_recorded_not_raised():
    report = measure_guess_rate([_item()], _BoomModel())

    assert report.checked == 0
    assert report.errors and "model unavailable" in report.errors[0]


def test_unparseable_reply_counts_as_failed_items():
    report = measure_guess_rate([_item(), _item()], _StubModel("I am not sure."))

    assert report.checked == 2
    assert report.failed == 2
    assert report.guessed == 0


def test_json_wrapped_in_a_code_fence_is_parsed():
    reply = "```json\n" + _verdicts(**{"0": (True, "stem echoes option A")}) + "\n```"
    report = measure_guess_rate([_item()], _StubModel(reply))

    assert report.guessed == 1
    assert report.flagged_indices == [0]


def test_guess_rate_is_reported_for_the_batch():
    model = _StubModel(
        _verdicts(**{"0": (True, "stem echoes option A"), "1": (False, "")})
    )
    report = measure_guess_rate([_item(), _item()], model)

    assert report.checked == 2
    assert report.guessed == 1
    assert report.guess_rate == pytest.approx(0.5)
    assert report.as_dict()["guess_rate"] == 0.5


def test_items_without_options_are_skipped():
    report = measure_guess_rate(
        [{"question_type": "FILL_IN_BLANK", "question": "____ exits a loop.", "options": []}],
        _StubModel(_verdicts()),
    )

    assert report.checked == 0
