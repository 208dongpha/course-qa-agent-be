"""Request validation for the AI-61 class-scoped chat endpoint."""

import uuid

import pytest
from pydantic import ValidationError

from app.schemas.chat import ChatRequest


def test_chat_request_normalizes_message() -> None:
    class_id = uuid.uuid4()

    payload = ChatRequest(message="  What is a neural network?  ", class_id=class_id)

    assert payload.message == "What is a neural network?"
    assert payload.class_id == class_id


@pytest.mark.parametrize("message", ["", " ", "\n\t"])
def test_chat_request_rejects_blank_message(message: str) -> None:
    with pytest.raises(ValidationError):
        ChatRequest(message=message, class_id=uuid.uuid4())


def test_chat_request_rejects_invalid_class_id() -> None:
    with pytest.raises(ValidationError):
        ChatRequest(message="What is unit 1 about?", class_id="not-a-uuid")


def test_chat_request_accepts_an_optional_session_id() -> None:
    session_id = uuid.uuid4()

    payload = ChatRequest(
        message="So when is the deadline?",
        class_id=uuid.uuid4(),
        session_id=session_id,
    )

    assert payload.session_id == session_id


def test_chat_request_rejects_an_invalid_session_id() -> None:
    with pytest.raises(ValidationError):
        ChatRequest(
            message="So when is the deadline?",
            class_id=uuid.uuid4(),
            session_id="not-a-session",
        )


def test_chat_request_rejects_a_question_below_the_minimum() -> None:
    """AC-01: a one-word question never reaches the assistant."""
    with pytest.raises(ValidationError) as excinfo:
        ChatRequest(message="Why?", class_id=uuid.uuid4())

    assert "too short" in str(excinfo.value)


def test_chat_request_accepts_a_question_at_the_minimum() -> None:
    """AC-06: exactly three words is valid."""
    payload = ChatRequest(message="What is this?", class_id=uuid.uuid4())

    assert payload.message == "What is this?"


def test_chat_request_rejects_a_question_above_the_maximum() -> None:
    """AC-02: a pasted assignment is refused before any model call."""
    with pytest.raises(ValidationError) as excinfo:
        ChatRequest(message=" ".join(["word"] * 201), class_id=uuid.uuid4())

    assert "too long" in str(excinfo.value)


def test_chat_request_accepts_a_question_at_the_maximum() -> None:
    message = " ".join(["word"] * 200)

    payload = ChatRequest(message=message, class_id=uuid.uuid4())

    assert payload.message == message


def test_chat_request_accepts_a_valid_question() -> None:
    payload = ChatRequest(
        message="How does gradient descent update the weights?",
        class_id=uuid.uuid4(),
    )

    assert payload.message == "How does gradient descent update the weights?"


def test_chat_request_counts_vietnamese_words_the_same_way() -> None:
    """AC-05: a short Vietnamese question is rejected on word count, not length."""
    with pytest.raises(ValidationError):
        ChatRequest(message="Tại sao?", class_id=uuid.uuid4())

    payload = ChatRequest(message="Mạng nơ-ron là gì vậy?", class_id=uuid.uuid4())

    assert payload.message == "Mạng nơ-ron là gì vậy?"
