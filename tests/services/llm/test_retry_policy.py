"""AI-186 — bounded retries for transient LLM errors."""

from __future__ import annotations

import asyncio
import random

import pytest
from google.genai import errors as genai_errors

from app.services.llm import retry


class ProviderError(Exception):
    def __init__(self, code: int, message: str = "provider error") -> None:
        super().__init__(f"{code} {message}")
        self.code = code


def _run(coro):
    return asyncio.run(coro)


# --- Classification (AC-02) ------------------------------------------------


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_transient_codes_are_retryable(code):
    assert retry.classify(ProviderError(code)) == "transient"
    assert retry.is_retryable(ProviderError(code)) is True


@pytest.mark.parametrize("code", [400, 401, 403])
def test_permanent_codes_are_never_retried(code):
    """AC-02: a bad request or a bad key fails the same way every time."""

    assert retry.classify(ProviderError(code)) == "permanent"
    assert retry.is_retryable(ProviderError(code)) is False


def test_google_genai_api_errors_are_classified_by_status():
    assert retry.classify(genai_errors.ClientError(429, {"error": {}})) == "transient"
    assert retry.classify(genai_errors.ServerError(503, {"error": {}})) == "transient"
    assert retry.classify(genai_errors.ClientError(401, {"error": {}})) == "permanent"
    assert retry.classify(genai_errors.ClientError(403, {"error": {}})) == "permanent"


def test_text_markers_classify_errors_without_a_status_code():
    assert retry.classify(RuntimeError("429 RESOURCE_EXHAUSTED")) == "transient"
    assert retry.classify(RuntimeError("503 UNAVAILABLE")) == "transient"
    assert retry.classify(RuntimeError("API key not valid")) == "permanent"
    assert retry.classify(RuntimeError("something odd happened")) == "unknown"


def test_unknown_errors_are_not_retried():
    """Without evidence the request is retryable, a retry only adds latency."""

    assert retry.is_retryable(RuntimeError("something odd happened")) is False


def test_timeouts_are_transient():
    assert retry.classify(TimeoutError("slow")) == "transient"


def test_langchain_rate_limit_error_is_transient_without_a_status_code():
    """Measured in AC-01: LangChain drops the 429 status but sets is_retryable."""

    from langchain_google_genai.chat_models import GoogleRateLimitError

    error = GoogleRateLimitError("RESOURCE_EXHAUSTED: 429 quota exceeded")
    assert retry.status_code(error) is None
    assert retry.classify(error) == "transient"


def test_transport_errors_are_transient():
    """httpx transport errors are not ConnectionError subclasses."""

    import httpx

    assert retry.classify(httpx.ConnectError("getaddrinfo failed")) == "transient"
    assert retry.classify(httpx.ReadTimeout("read timed out")) == "transient"


# --- Backoff (AC-02, AC-06) ------------------------------------------------


def test_backoff_grows_exponentially_and_is_jittered():
    rng = random.Random(7)
    delays = [
        retry.backoff_delay(attempt, base_seconds=0.5, max_seconds=4.0, rng=rng)
        for attempt in range(5)
    ]

    ceilings = [0.5, 1.0, 2.0, 4.0, 4.0]
    for delay, ceiling in zip(delays, ceilings, strict=True):
        assert 0.0 <= delay <= ceiling
    # Jitter means two draws at the same attempt are not identical.
    assert retry.backoff_delay(
        3, base_seconds=0.5, max_seconds=4.0, rng=rng
    ) != retry.backoff_delay(3, base_seconds=0.5, max_seconds=4.0, rng=rng)


def test_backoff_never_exceeds_the_delay_cap():
    rng = random.Random(1)
    for attempt in range(20):
        assert retry.backoff_delay(attempt, base_seconds=1.0, max_seconds=2.0, rng=rng) <= 2.0


# --- Retry loop (AC-06) ----------------------------------------------------


def test_transient_error_is_retried_until_it_succeeds():
    calls = {"n": 0}
    waits: list[float] = []

    async def operation():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ProviderError(503)
        return "ok"

    async def fake_sleep(delay):
        waits.append(delay)

    stats = retry.RetryStats()
    result = _run(
        retry.call_with_retries(
            operation, stats=stats, max_attempts=5, sleep=fake_sleep, rng=random.Random(3)
        )
    )

    assert result == "ok"
    assert calls["n"] == 3
    assert stats.attempts == 3
    assert stats.retries == 2
    assert len(waits) == 2
    assert stats.status_counts == {503: 2}


def test_permanent_error_is_raised_without_a_retry():
    calls = {"n": 0}

    async def operation():
        calls["n"] += 1
        raise ProviderError(401)

    async def fake_sleep(_delay):  # pragma: no cover - must not be called
        raise AssertionError("a permanent error must not sleep")

    stats = retry.RetryStats()
    with pytest.raises(ProviderError):
        _run(retry.call_with_retries(operation, stats=stats, sleep=fake_sleep))

    assert calls["n"] == 1
    assert stats.retries == 0
    assert stats.give_ups == 1


def test_attempt_cap_stops_the_loop():
    """AC-06: the attempt count is a hard cap."""

    calls = {"n": 0}

    async def operation():
        calls["n"] += 1
        raise ProviderError(429)

    async def fake_sleep(_delay):
        return None

    stats = retry.RetryStats()
    with pytest.raises(ProviderError):
        _run(
            retry.call_with_retries(
                operation, stats=stats, max_attempts=3, sleep=fake_sleep, rng=random.Random(1)
            )
        )

    assert calls["n"] == 3
    assert stats.attempts == 3
    assert stats.give_ups == 1


def test_wait_cap_stops_the_loop_before_the_next_sleep():
    """AC-06: total backoff time is a hard cap, not just a per-delay cap."""

    calls = {"n": 0}
    slept: list[float] = []

    async def operation():
        calls["n"] += 1
        raise ProviderError(503)

    async def fake_sleep(delay):
        slept.append(delay)

    stats = retry.RetryStats()
    with pytest.raises(ProviderError):
        _run(
            retry.call_with_retries(
                operation,
                stats=stats,
                max_attempts=10,
                max_wait_seconds=0.6,
                sleep=fake_sleep,
                rng=random.Random(11),
            )
        )

    assert sum(slept) <= 0.6
    assert calls["n"] < 10
    assert stats.give_ups == 1


def test_stats_report_the_measured_shape():
    stats = retry.RetryStats(attempts=3, retries=2, waits=[0.2, 0.4], give_ups=1)
    stats.record_status(429)
    stats.record_status(429)
    stats.record_status(None)

    assert stats.as_dict() == {
        "attempts": 3,
        "retries": 2,
        "give_ups": 1,
        "total_wait_seconds": 0.6,
        "status_counts": {429: 2},
    }
