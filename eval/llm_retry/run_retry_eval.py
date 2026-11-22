"""AI-186 — measure the transient LLM error rate and the retry policy's effect.

Runs N real Gemini requests through the production gateway path and records, for
each request, the outcome and the retry counters:

* counts of 429, 500 and 503 responses,
* how many requests were given up on,
* how many succeeded.

Two modes:

``--mode baseline``  one attempt per request, no retries (the pre-AI-186
                     behaviour, which is what AC-01 measures).
``--mode retry``     the AI-186 policy: bounded backoff with jitter, transient
                     codes only (AC-05 re-measures the same workload).

The workload is deterministic: the same N prompts in the same order, so the two
runs differ only in the retry policy.

One command, from the backend root::

    uv run python eval/llm_retry/run_retry_eval.py --requests 60 --mode baseline
    uv run python eval/llm_retry/run_retry_eval.py --requests 60 --mode retry

``--dry-run`` exercises the harness wiring against a simulated provider and
needs no API key; its numbers are not a measurement of the real provider.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

EVAL_DIR = Path(__file__).resolve().parent
DEFAULT_REPORT = EVAL_DIR / "results" / "latest.md"

# Short, deterministic prompts. The content does not matter for error rates;
# keeping them small keeps the run cheap and inside the free-tier quota.
PROMPTS = (
    "Reply with the single word: ok.",
    "What is 2 + 2? Reply with the number only.",
    "Name one Python built-in type. One word.",
    "Reply with the word: ready.",
    "How many days are in a week? Reply with the number.",
)


# --- Simulated provider (dry run only) -------------------------------------


class SimulatedProviderError(Exception):
    """Stand-in for a provider error carrying an HTTP status code."""

    def __init__(self, code: int) -> None:
        super().__init__(f"{code} simulated provider error")
        self.code = code


class SimulatedProvider:
    """Deterministic error mix used by ``--dry-run``.

    Roughly 30% of calls fail: 429 most often, then 503, then 500. The sequence
    is seeded so baseline and retry runs see the same failures.
    """

    def __init__(self, seed: int = 186) -> None:
        self._rng = random.Random(seed)
        self.calls = 0

    async def complete(self, _prompt: str) -> str:
        self.calls += 1
        roll = self._rng.random()
        if roll < 0.18:
            raise SimulatedProviderError(429)
        if roll < 0.24:
            raise SimulatedProviderError(503)
        if roll < 0.30:
            raise SimulatedProviderError(500)
        return "ok"


# --- Real provider ---------------------------------------------------------


class GeminiProvider:
    """One Gemini call through the production model factory."""

    def __init__(self, model: str) -> None:
        from app.config import settings
        from app.services.llm.provider import get_llm_model

        if not settings.google_api_key:
            raise SystemExit(
                "GEMINI_API_KEY is not set. Use --dry-run to exercise the harness "
                "without a key, or fill .env to measure the real provider."
            )
        self._llm = get_llm_model(model=model)

    async def complete(self, prompt: str) -> str:
        response = await asyncio.wait_for(self._llm.ainvoke(prompt), timeout=60.0)
        content = getattr(response, "content", response)
        return content if isinstance(content, str) else str(content)


# --- Measurement -----------------------------------------------------------


@dataclass
class RequestOutcome:
    index: int
    ok: bool
    error_code: int | None
    attempts: int
    retries: int
    wait_seconds: float
    latency_ms: float
    error_type: str | None = None
    error_text: str | None = None


@dataclass
class RunResult:
    mode: str
    provider: str
    requests: int
    outcomes: list[RequestOutcome] = field(default_factory=list)

    @property
    def succeeded(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.ok)

    @property
    def gave_up(self) -> int:
        return sum(1 for outcome in self.outcomes if not outcome.ok)

    @property
    def success_rate(self) -> float:
        return self.succeeded / self.requests if self.requests else 0.0

    def status_counts(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        for outcome in self.outcomes:
            if outcome.error_code is not None:
                counts[outcome.error_code] = counts.get(outcome.error_code, 0) + 1
        return dict(sorted(counts.items()))

    @property
    def total_retries(self) -> int:
        return sum(outcome.retries for outcome in self.outcomes)

    @property
    def total_wait_seconds(self) -> float:
        return sum(outcome.wait_seconds for outcome in self.outcomes)

    def latency_percentile(self, percentile: float) -> float:
        values = sorted(outcome.latency_ms for outcome in self.outcomes)
        if not values:
            return 0.0
        rank = max(1, -(-int(percentile * len(values)) // 100))
        return values[rank - 1]

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "provider": self.provider,
            "requests": self.requests,
            "succeeded": self.succeeded,
            "gave_up": self.gave_up,
            "success_rate": round(self.success_rate, 4),
            "status_counts": self.status_counts(),
            "total_retries": self.total_retries,
            "total_wait_seconds": round(self.total_wait_seconds, 3),
            "p50_latency_ms": round(self.latency_percentile(50), 1),
            "p95_latency_ms": round(self.latency_percentile(95), 1),
            "failures": [
                {
                    "index": outcome.index,
                    "error_code": outcome.error_code,
                    "error_type": outcome.error_type,
                    "error_text": outcome.error_text,
                }
                for outcome in self.outcomes
                if not outcome.ok
            ],
        }


async def run_workload(
    provider,
    *,
    requests: int,
    mode: str,
    max_attempts: int | None = None,
    max_wait_seconds: float | None = None,
) -> RunResult:
    """Send ``requests`` prompts, with or without the AI-186 retry policy."""

    from app.services.llm import retry as retry_policy

    result = RunResult(mode=mode, provider=type(provider).__name__, requests=requests)
    for index in range(requests):
        prompt = PROMPTS[index % len(PROMPTS)]
        stats = retry_policy.RetryStats()
        started = time.perf_counter()
        error_code: int | None = None
        error_type: str | None = None
        error_text: str | None = None
        ok = False
        try:
            if mode == "retry":
                await retry_policy.call_with_retries(
                    lambda _prompt=prompt: provider.complete(_prompt),
                    stats=stats,
                    max_attempts=max_attempts,
                    max_wait_seconds=max_wait_seconds,
                )
            else:
                await provider.complete(prompt)
            ok = True
        except Exception as error:  # noqa: BLE001 - every failure is a data point
            error_code = retry_policy.status_code(error)
            error_type = type(error).__name__
            error_text = str(error)[:200]
        latency_ms = (time.perf_counter() - started) * 1000.0
        result.outcomes.append(
            RequestOutcome(
                index=index,
                ok=ok,
                error_code=error_code,
                attempts=stats.attempts if mode == "retry" else 1,
                retries=stats.retries,
                wait_seconds=stats.total_wait_seconds,
                latency_ms=latency_ms,
                error_type=error_type,
                error_text=error_text,
            )
        )
    return result


# --- Reporting -------------------------------------------------------------


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def render_report(results: Sequence[RunResult], *, dry_run: bool) -> str:
    lines = [
        "# AI-186 — LLM transient error rate and retry effect",
        "",
        "Generated by `eval/llm_retry/run_retry_eval.py`; do not edit by hand.",
        "",
    ]
    if dry_run:
        lines += [
            "> **Dry run.** These numbers come from a simulated provider and are",
            "> not a measurement of Gemini. Re-run without `--dry-run` for real data.",
            "",
        ]
    lines += [
        "| mode | requests | succeeded | gave up | success rate | 429 | 500 | 503 | retries | wait (s) | p50 ms | p95 ms |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for result in results:
        counts = result.status_counts()
        lines.append(
            f"| {result.mode} | {result.requests} | {result.succeeded} | {result.gave_up} | "
            f"{_pct(result.success_rate)} | {counts.get(429, 0)} | {counts.get(500, 0)} | "
            f"{counts.get(503, 0)} | {result.total_retries} | "
            f"{result.total_wait_seconds:.2f} | {result.latency_percentile(50):.0f} | "
            f"{result.latency_percentile(95):.0f} |"
        )
    if len(results) == 2:
        baseline, retried = results
        lines += [
            "",
            "## Effect of the retry policy (AC-05)",
            "",
            (
                f"- Success rate: {_pct(baseline.success_rate)} -> "
                f"{_pct(retried.success_rate)} "
                f"({(retried.success_rate - baseline.success_rate) * 100:+.1f} points)."
            ),
            f"- Give-ups: {baseline.gave_up} -> {retried.gave_up}.",
            f"- Added wait: {retried.total_wait_seconds:.2f}s across {retried.requests} requests.",
        ]
    lines.append("")
    return "\n".join(lines)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--requests", type=int, default=60)
    parser.add_argument("--mode", choices=("baseline", "retry", "both"), default="both")
    parser.add_argument("--model", default=None, help="Override the chat model.")
    parser.add_argument("--dry-run", action="store_true", help="Use a simulated provider.")
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--json", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    modes = ("baseline", "retry") if args.mode == "both" else (args.mode,)

    results: list[RunResult] = []
    for mode in modes:
        if args.dry_run:
            provider = SimulatedProvider()
        else:
            from app.config import settings

            provider = GeminiProvider(args.model or settings.llm_model)
        results.append(asyncio.run(run_workload(provider, requests=args.requests, mode=mode)))
        print(f"{mode}: {results[-1].as_dict()}", file=sys.stderr)

    report = render_report(results, dry_run=args.dry_run)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(report, encoding="utf-8")
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            json.dumps(
                {"dry_run": args.dry_run, "runs": [result.as_dict() for result in results]},
                indent=2,
            ),
            encoding="utf-8",
        )
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
