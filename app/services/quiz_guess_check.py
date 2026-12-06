"""Answer-cue checks for generated quiz items (AI-206).

A quiz measures understanding only if the answer cannot be picked from the shape
of the item. Two independent checks run on the parsed generator output:

* :func:`measure_option_balance` is deterministic. It compares the correct
  option's length with the mean of the distractors and flags the item when the
  correct option is visibly longer, which is the cheapest cue to exploit.
* :func:`measure_guess_rate` asks a separate model call to review the whole
  batch for answer-revealing tells. The prompt never contains the answer key, so
  the model judges the wording instead of recalling the subject.

Both are pure with respect to the database. The review takes the model as an
argument so tests can supply a stub instead of calling Gemini.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# A correct option may run a little longer than the distractors without giving
# itself away; past this share of the distractor mean it is a cue.
LENGTH_CUE_RATIO = 1.25
LENGTH_CUE_MIN_GAP = 8

# Share of items the reviewer may flag before the batch is considered guessable.
# Four options give 25% by chance, so anything well above that means the items
# carry a tell.
DEFAULT_GUESS_RATE_THRESHOLD = 0.5

GUESS_FLAG = "ANSWER_GUESSABLE"
LENGTH_FLAG = "ANSWER_LENGTH_CUE"

# One review call covers the whole batch. Asking the model to answer each item
# blind instead cost one call per item and measured the model's prior knowledge
# of the subject rather than the item's wording, so every item was flagged.
_LEAK_PROMPT = """You are a test-quality reviewer for a university exam. You are NOT answering the questions.

For each numbered question below, decide whether a student who has NOT studied the material could pick the correct answer from the wording alone. Judge only the question and its options. Do not use outside knowledge of the subject.

Look for these tells:
- one option is noticeably longer, more detailed, or more technical than the others
- one option is the only one that sounds like a textbook definition
- the stem echoes the wording of one option
- distractors are obviously wrong or absurd
- grammatical agreement between stem and only one option

Return ONLY a JSON object mapping each question number to an object with "leaks" (true/false) and "reason" (short phrase, empty string when false).

QUESTIONS:
{questions}
"""


@dataclass(frozen=True)
class OptionBalance:
    """Length comparison for one item's options."""

    correct_length: int
    distractor_mean: float
    cue: bool
    reason: str | None = None


def _option_texts(item: dict[str, Any]) -> list[tuple[str, str, bool]]:
    """Return ``(label, text, is_correct)`` for every usable option."""
    options = item.get("options")
    if not isinstance(options, list):
        return []
    rows: list[tuple[str, str, bool]] = []
    for index, option in enumerate(options):
        if not isinstance(option, dict):
            continue
        text = option.get("option_text")
        if not isinstance(text, str) or not text.strip():
            continue
        label = str(option.get("option_label") or chr(65 + index)).upper()
        rows.append((label, text.strip(), bool(option.get("is_correct"))))
    return rows


def measure_option_balance(item: dict[str, Any]) -> OptionBalance | None:
    """Compare the correct option's length with the distractor mean.

    Returns ``None`` for items that are not single-answer multiple choice, or
    that do not have both a correct option and at least one distractor.
    """
    rows = _option_texts(item)
    correct = [len(text) for _, text, is_correct in rows if is_correct]
    wrong = [len(text) for _, text, is_correct in rows if not is_correct]
    if not correct or not wrong:
        return None

    correct_length = max(correct)
    distractor_mean = sum(wrong) / len(wrong)
    gap = correct_length - distractor_mean
    cue = gap >= LENGTH_CUE_MIN_GAP and correct_length > distractor_mean * LENGTH_CUE_RATIO
    reason = None
    if cue:
        reason = (
            f"correct option is {correct_length} chars against a distractor mean of "
            f"{distractor_mean:.1f}, which gives the answer away"
        )
    return OptionBalance(
        correct_length=correct_length,
        distractor_mean=distractor_mean,
        cue=cue,
        reason=reason,
    )


def _render_batch(items: Sequence[dict[str, Any]]) -> str:
    """Render stems and options only; the answer key never reaches the prompt."""
    blocks: list[str] = []
    for position, item in enumerate(items):
        options = "\n".join(
            f"  {label}. {text}" for label, text, _ in _option_texts(item)
        )
        blocks.append(f"[{position}] {str(item.get('question', '')).strip()}\n{options}")
    return "\n\n".join(blocks)


def _parse_leak_verdicts(raw: Any) -> dict[int, tuple[bool, str]]:
    """Map question position to ``(leaks, reason)`` from the reviewer reply."""
    if isinstance(raw, list):
        raw = "".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part)
            for part in raw
        )
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(raw or "").strip(), flags=re.IGNORECASE)
    match = re.search(r"\{[\s\S]*\}", text)
    if not match:
        return {}
    try:
        payload = json.loads(match.group(0))
    except (TypeError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}

    verdicts: dict[int, tuple[bool, str]] = {}
    for key, value in payload.items():
        digits = re.sub(r"\D", "", str(key))
        if not digits or not isinstance(value, dict):
            continue
        verdicts[int(digits)] = (
            bool(value.get("leaks")),
            str(value.get("reason") or "").strip(),
        )
    return verdicts


@dataclass
class GuessReport:
    """Outcome of the answer-cue review over one generated batch."""

    checked: int = 0
    guessed: int = 0
    failed: int = 0
    flagged: list[str] = field(default_factory=list)
    flagged_indices: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def guess_rate(self) -> float:
        return self.guessed / self.checked if self.checked else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "guessed": self.guessed,
            "failed": self.failed,
            "guess_rate": round(self.guess_rate, 3),
            "flagged": list(self.flagged),
            "errors": list(self.errors),
        }


def measure_guess_rate(
    items: Sequence[dict[str, Any]],
    model: Any,
    *,
    threshold: float = DEFAULT_GUESS_RATE_THRESHOLD,
) -> GuessReport:
    """Review the batch for answer-revealing tells in one model call.

    The reviewer sees the stems and options but never the answer key, so it
    judges the wording instead of recalling the subject. An item is flagged only
    when the reviewer names a concrete tell, which keeps a vague "looks easy"
    verdict from drowning the teacher in noise. A model error is recorded and
    skipped; it never fails the batch, because the check is advisory and the
    teacher still reviews the draft.
    """
    report = GuessReport()
    reviewable = [
        (index, item)
        for index, item in enumerate(items)
        if len(_option_texts(item)) >= 2
        and isinstance(item.get("question"), str)
        and item["question"].strip()
    ]
    if not reviewable:
        return report

    try:
        response = model.invoke(
            _LEAK_PROMPT.format(
                questions=_render_batch([item for _, item in reviewable])
            )
        )
        raw = response.content if hasattr(response, "content") else response
        verdicts = _parse_leak_verdicts(raw)
    except Exception as exc:  # noqa: BLE001 - model boundary
        report.errors.append(f"{type(exc).__name__}: {exc}")
        return report

    for position, (index, _) in enumerate(reviewable):
        report.checked += 1
        verdict = verdicts.get(position)
        if verdict is None:
            report.failed += 1
            continue
        leaks, reason = verdict
        if leaks and reason:
            report.guessed += 1
            report.flagged.append(f"item {index}: {reason}")
            report.flagged_indices.append(index)

    if report.checked and report.guess_rate >= threshold:
        logger.warning(
            "Quiz batch is guessable: %s of %s items carry an answer cue (rate %.2f).",
            report.guessed,
            report.checked,
            report.guess_rate,
        )
    return report


def answer_cue_flags(item: dict[str, Any]) -> list[str]:
    """Return the deterministic cue flags for one item, for the review screen."""
    balance = measure_option_balance(item)
    if balance is not None and balance.cue:
        return [LENGTH_FLAG]
    return []
