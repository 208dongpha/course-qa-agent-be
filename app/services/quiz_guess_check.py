"""Answer-cue checks for generated quiz items (AI-206).

A quiz measures understanding only if the answer cannot be picked from the shape
of the item. Two independent checks run on the parsed generator output:

* :func:`measure_option_balance` is deterministic. It compares the correct
  option's length with the mean of the distractors and flags the item when the
  correct option is visibly longer, which is the cheapest cue to exploit.
* :func:`guess_correct_option` asks a separate model call that sees only the
  stem and the options — never the answer key — to pick the option it believes
  is correct. An item guessed too often is flagged for teacher review.

Both are pure with respect to the database. The guess check takes the model as
an argument so tests can supply a stub instead of calling Gemini.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# A correct option may run a little longer than the distractors without giving
# itself away; past this share of the distractor mean it is a cue.
LENGTH_CUE_RATIO = 1.25
LENGTH_CUE_MIN_GAP = 8

# Share of items the blind guesser may get right before the batch is considered
# guessable. Four options give 25% by chance, so anything well above that means
# the items carry a tell.
DEFAULT_GUESS_RATE_THRESHOLD = 0.5

GUESS_FLAG = "ANSWER_GUESSABLE"
LENGTH_FLAG = "ANSWER_LENGTH_CUE"

# Each guess is one model call; a batch of 90 items would otherwise run them
# one after another inside a single request.
DEFAULT_GUESS_WORKERS = 8

_GUESS_PROMPT = """You are a student who has NOT studied this material.
You see only a question and its options. Pick the option you would guess.

Answer with the option label alone (for example: B). No explanation.

Question: {question}

Options:
{options}
"""

_LABEL_PATTERN = re.compile(r"\b([A-F])\b")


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


def _render_options(rows: Sequence[tuple[str, str, bool]]) -> str:
    return "\n".join(f"{label}. {text}" for label, text, _ in rows)


def _parse_label(raw: Any) -> str | None:
    if isinstance(raw, list):
        raw = "".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in raw)
    text = str(raw or "").strip().upper()
    if not text:
        return None
    match = _LABEL_PATTERN.search(text)
    return match.group(1) if match else None


def guess_correct_option(
    item: dict[str, Any],
    model: Any,
) -> str | None:
    """Ask ``model`` to pick the correct option without seeing the answer key.

    Returns the guessed label, or ``None`` when the model's reply names no
    option. The prompt deliberately excludes ``is_correct`` and the explanation.
    """
    rows = _option_texts(item)
    if len(rows) < 2:
        return None
    question = item.get("question")
    if not isinstance(question, str) or not question.strip():
        return None

    prompt = _GUESS_PROMPT.format(
        question=question.strip(),
        options=_render_options(rows),
    )
    response = model.invoke(prompt)
    raw = response.content if hasattr(response, "content") else response
    return _parse_label(raw)


def _correct_label(item: dict[str, Any]) -> str | None:
    for label, _, is_correct in _option_texts(item):
        if is_correct:
            return label
    return None


@dataclass
class GuessReport:
    """Outcome of the blind-guess pass over one generated batch."""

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
    max_workers: int = DEFAULT_GUESS_WORKERS,
) -> GuessReport:
    """Guess every item blind and flag the ones the guesser got right.

    A model error on one item is recorded and skipped; it never fails the batch,
    because the guess check is advisory and the teacher still reviews the draft.

    The guesses are independent, so they run on a bounded pool. A batch of 90
    items would otherwise hold the request open for 90 sequential model calls.
    """
    report = GuessReport()
    candidates: list[tuple[int, str]] = []
    for index, item in enumerate(items):
        if not _option_texts(item):
            continue
        correct = _correct_label(item)
        if correct is None:
            continue
        candidates.append((index, correct))

    if not candidates:
        return report

    def _guess(entry: tuple[int, str]) -> tuple[int, str, str | None, str | None]:
        index, correct = entry
        try:
            return index, correct, guess_correct_option(items[index], model), None
        except Exception as exc:  # noqa: BLE001 - model boundary
            return index, correct, None, f"item {index}: {type(exc).__name__}: {exc}"

    workers = max(1, min(max_workers, len(candidates)))
    if workers == 1:
        outcomes = [_guess(entry) for entry in candidates]
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            outcomes = list(executor.map(_guess, candidates))

    for index, correct, guess, error in sorted(outcomes, key=lambda row: row[0]):
        if error is not None:
            report.errors.append(error)
            continue
        report.checked += 1
        if guess is None:
            report.failed += 1
            continue
        if guess == correct:
            report.guessed += 1
            report.flagged.append(f"item {index}: guessed {guess} (correct {correct})")
            report.flagged_indices.append(index)

    if report.checked and report.guess_rate >= threshold:
        logger.warning(
            "Quiz batch is guessable: %s of %s items guessed blind (rate %.2f).",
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
