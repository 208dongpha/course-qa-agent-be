"""Word-count bounds on a student question (AI-141)."""

import pytest

from app.core.word_limit import count_words, validate_word_count


def test_counts_whitespace_separated_words() -> None:
    assert count_words("What is a neural network?") == 5


def test_ignores_leading_trailing_and_repeated_whitespace() -> None:
    assert count_words("   What \n\n is\t a  network?  ") == 4


def test_counts_zero_for_blank_text() -> None:
    assert count_words("   \n\t ") == 0


def test_vietnamese_and_english_count_the_same_way() -> None:
    """AC-05: counting is by words, so a Vietnamese question is not penalised."""
    assert count_words("Mạng nơ-ron là gì?") == 4
    assert count_words("What is a neural network?") == 5


def test_below_minimum_is_rejected_with_the_missing_count() -> None:
    """AC-01: the message tells the student how many words are still missing."""
    with pytest.raises(ValueError) as excinfo:
        validate_word_count("Why?", minimum=3, maximum=200)
    message = str(excinfo.value)
    assert "too short" in message
    assert "1 of at least 3 words" in message
    assert "Add 2 more words" in message


def test_exact_minimum_is_accepted() -> None:
    """AC-06: the boundary itself is valid, not off by one."""
    text = "What is this?"
    assert validate_word_count(text, minimum=3, maximum=200) == text


def test_exact_maximum_is_accepted() -> None:
    text = " ".join(["word"] * 200)
    assert validate_word_count(text, minimum=3, maximum=200) == text


def test_above_maximum_is_rejected_with_the_excess_count() -> None:
    """AC-02: the message tells the student how many words over they are."""
    text = " ".join(["word"] * 201)
    with pytest.raises(ValueError) as excinfo:
        validate_word_count(text, minimum=3, maximum=200)
    message = str(excinfo.value)
    assert "too long" in message
    assert "201 words, at most 200 allowed" in message
    assert "Remove 1 word" in message


def test_a_valid_question_passes_through_unchanged() -> None:
    text = "How does gradient descent update the weights?"
    assert validate_word_count(text, minimum=3, maximum=200) == text


def test_limits_default_to_the_configured_settings(monkeypatch) -> None:
    """AC-04: the bounds come from settings, so they change without a rebuild."""
    from app.core import word_limit

    monkeypatch.setattr(word_limit.settings, "question_min_words", 5)
    monkeypatch.setattr(word_limit.settings, "question_max_words", 10)

    assert word_limit.word_limits() == (5, 10)
    with pytest.raises(ValueError):
        validate_word_count("four words only here")
    assert validate_word_count(" ".join(["w"] * 10)) == " ".join(["w"] * 10)
