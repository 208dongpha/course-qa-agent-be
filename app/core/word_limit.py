"""Word-count bounds for a student question (AI-141).

A one-word question ("why?") cannot be answered usefully, and a whole
assignment pasted into the box cannot be answered at all. Both ends are bounded
by **words**, not characters, so Vietnamese and English behave the same: a
Vietnamese question packs the same meaning into fewer characters, and a
character limit would reject it far earlier than an English one.

The frontend mirrors this counting rule in ``features/chat/word-limit.ts`` so
the hint it shows and the 422 the API returns always agree. Keep the two in
step: whitespace-separated tokens, trimmed, empty tokens ignored.
"""

from __future__ import annotations

from app.config.config import settings

MIN_WORDS = 3
MAX_WORDS = 200


def count_words(text: str) -> int:
    """Count whitespace-separated words, ignoring leading/trailing space.

    ``str.split()`` with no argument splits on any run of whitespace and drops
    empty strings, which is what makes this correct for both languages and for
    a question pasted with stray newlines.
    """

    return len(text.split())


def word_limits() -> tuple[int, int]:
    """Return the configured ``(min_words, max_words)`` pair."""

    return settings.question_min_words, settings.question_max_words


def validate_word_count(text: str, *, minimum: int | None = None, maximum: int | None = None) -> str:
    """Return ``text`` unchanged, or raise ``ValueError`` with a readable reason.

    The message names the actual count and the bound it broke, because the
    student sees it verbatim in the 422 envelope.
    """

    low, high = word_limits()
    minimum = low if minimum is None else minimum
    maximum = high if maximum is None else maximum

    count = count_words(text)
    if count < minimum:
        missing = minimum - count
        noun = "word" if missing == 1 else "words"
        raise ValueError(
            f"Question is too short: {count} of at least {minimum} words. "
            f"Add {missing} more {noun}."
        )
    if count > maximum:
        excess = count - maximum
        noun = "word" if excess == 1 else "words"
        raise ValueError(
            f"Question is too long: {count} words, at most {maximum} allowed. "
            f"Remove {excess} {noun}."
        )
    return text
