"""Bounded retries for transient LLM provider errors (AI-186).

A provider hiccup (429, 500, 503) is retried with exponential backoff and
jitter. Permanent errors (400, 401, 403) are never retried: the same request
will fail the same way, and retrying only delays the error the student sees.

Two hard caps bound every retry loop:

* ``max_attempts`` — total attempts, including the first one.
* ``max_wait_seconds`` — total time spent sleeping between attempts.

The streaming path additionally never retries after the first chunk has been
sent to the client (AC-03): a retry there would repeat content the student has
already read. The caller enforces that by only retrying before the first yield.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

# Status codes worth retrying: rate limits and server-side failures.
TRANSIENT_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
# Status codes that must never be retried: the request itself is wrong.
PERMANENT_STATUS_CODES = frozenset({400, 401, 403, 404})

# Text markers used when the provider error carries no structured status code
# (LangChain wraps some errors, and older SDK paths raise plain exceptions).
_TRANSIENT_MARKERS = (
    "resource_exhausted",
    "429",
    "500",
    "502",
    "503",
    "504",
    "unavailable",
    "internal error",
    "deadline exceeded",
    "temporarily unavailable",
    "rate limit",
)
_PERMANENT_MARKERS = (
    "invalid_argument",
    "api key not valid",
    "api_key_invalid",
    "unauthenticated",
    "permission_denied",
    " 400",
    " 401",
    " 403",
)


@dataclass
class RetryStats:
    """Counters for one retry loop, reported in logs and the eval harness."""

    attempts: int = 0
    retries: int = 0
    waits: list[float] = field(default_factory=list)
    give_ups: int = 0
    status_counts: dict[int, int] = field(default_factory=dict)

    @property
    def total_wait_seconds(self) -> float:
        return sum(self.waits)

    def record_status(self, status: int | None) -> None:
        if status is not None:
            self.status_counts[status] = self.status_counts.get(status, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "attempts": self.attempts,
            "retries": self.retries,
            "give_ups": self.give_ups,
            "total_wait_seconds": round(self.total_wait_seconds, 3),
            "status_counts": dict(sorted(self.status_counts.items())),
        }


def status_code(error: BaseException) -> int | None:
    """Extract an HTTP status code from a provider exception, if it has one."""

    code = getattr(error, "code", None)
    if isinstance(code, int):
        return code
    status = getattr(error, "status_code", None)
    if isinstance(status, int):
        return status
    response = getattr(error, "response", None)
    response_status = getattr(response, "status_code", None)
    if isinstance(response_status, int):
        return response_status
    return None


def classify(error: BaseException) -> str:
    """Return ``"transient"``, ``"permanent"`` or ``"unknown"`` for an error.

    A structured status code wins over text matching. ``unknown`` errors are not
    retried: without evidence that the request is retryable, a retry can only
    add latency to a failure that will repeat.
    """

    code = status_code(error)
    if code is not None:
        if code in TRANSIENT_STATUS_CODES:
            return "transient"
        if code in PERMANENT_STATUS_CODES:
            return "permanent"
        if 500 <= code < 600:
            return "transient"
        if 400 <= code < 500:
            return "permanent"
        return "unknown"

    if isinstance(error, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return "transient"

    # LangChain wraps provider errors in ModelRateLimitError / ModelServerError
    # and drops the HTTP status code, but it does expose ``is_retryable``. The
    # measured baseline (AI-186 AC-01) hit exactly this: a real 429 arrived as
    # GoogleRateLimitError with no ``.code``.
    if getattr(error, "is_retryable", None) is True:
        return "transient"

    # Transport failures (httpx.ConnectError, ReadError, ...) are not
    # ConnectionError subclasses, so match the module instead.
    if type(error).__module__.startswith(("httpx", "httpcore", "aiohttp")):
        return "transient"

    message = str(error).lower()
    if any(marker in message for marker in _PERMANENT_MARKERS):
        return "permanent"
    if any(marker in message for marker in _TRANSIENT_MARKERS):
        return "transient"
    return "unknown"


def is_retryable(error: BaseException) -> bool:
    """True only for errors the policy is allowed to retry (AC-02)."""

    return classify(error) == "transient"


def backoff_delay(
    attempt: int,
    *,
    base_seconds: float | None = None,
    max_seconds: float | None = None,
    rng: random.Random | None = None,
) -> float:
    """Exponential backoff with full jitter for the given zero-based attempt.

    Full jitter (``random() * ceiling``) spreads retries from many clients so a
    provider outage does not turn into a synchronized retry storm.
    """

    base = settings.llm_retry_base_seconds if base_seconds is None else base_seconds
    ceiling = settings.llm_retry_max_delay_seconds if max_seconds is None else max_seconds
    exponential = min(ceiling, base * (2**attempt))
    generator = rng or random
    return generator.uniform(0.0, exponential)


async def call_with_retries[T](
    operation: Callable[[], Awaitable[T]],
    *,
    stats: RetryStats | None = None,
    max_attempts: int | None = None,
    max_wait_seconds: float | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    rng: random.Random | None = None,
) -> T:
    """Run ``operation`` with bounded retries on transient errors.

    Raises the last error when the attempt cap, the wait cap, or a non-retryable
    error ends the loop. ``stats`` is filled in place so callers can log what
    happened without changing the return type.
    """

    attempts_cap = settings.llm_retry_max_attempts if max_attempts is None else max_attempts
    wait_cap = settings.llm_retry_max_wait_seconds if max_wait_seconds is None else max_wait_seconds
    counters = stats if stats is not None else RetryStats()
    started = time.monotonic()

    attempt = 0
    while True:
        counters.attempts += 1
        try:
            return await operation()
        except Exception as error:
            counters.record_status(status_code(error))
            if not is_retryable(error):
                counters.give_ups += 1
                raise
            attempt += 1
            if attempt >= attempts_cap:
                counters.give_ups += 1
                logger.warning(
                    "Giving up after %d attempts (attempt cap %d): %s",
                    counters.attempts,
                    attempts_cap,
                    type(error).__name__,
                )
                raise
            delay = backoff_delay(attempt - 1, rng=rng)
            elapsed = time.monotonic() - started
            if counters.total_wait_seconds + delay > wait_cap or elapsed + delay > wait_cap:
                counters.give_ups += 1
                logger.warning(
                    "Giving up: next retry would exceed the %.1fs wait cap (waited %.2fs).",
                    wait_cap,
                    counters.total_wait_seconds,
                )
                raise
            counters.retries += 1
            counters.waits.append(delay)
            logger.info(
                "Transient LLM error (%s); retry %d/%d in %.2fs.",
                type(error).__name__,
                counters.retries,
                attempts_cap - 1,
                delay,
            )
            await sleep(delay)
