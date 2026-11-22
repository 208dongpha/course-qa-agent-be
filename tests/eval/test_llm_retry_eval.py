"""AI-186 — the retry measurement harness stays runnable and honest."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

EVAL_DIR = Path(__file__).resolve().parents[2] / "eval" / "llm_retry"


def _load_harness():
    spec = importlib.util.spec_from_file_location(
        "ai186_run_retry_eval", EVAL_DIR / "run_retry_eval.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def harness():
    return _load_harness()


def test_simulated_provider_is_deterministic(harness):
    first = harness.SimulatedProvider()
    second = harness.SimulatedProvider()

    async def collect(provider):
        outcomes = []
        for index in range(20):
            try:
                await provider.complete(harness.PROMPTS[index % len(harness.PROMPTS)])
                outcomes.append("ok")
            except Exception as error:  # noqa: BLE001 - the code is the data point
                outcomes.append(getattr(error, "code", None))
        return outcomes

    import asyncio

    assert asyncio.run(collect(first)) == asyncio.run(collect(second))


def test_baseline_mode_never_retries(harness):
    import asyncio

    result = asyncio.run(
        harness.run_workload(harness.SimulatedProvider(), requests=40, mode="baseline")
    )

    assert result.total_retries == 0
    assert all(outcome.attempts == 1 for outcome in result.outcomes)
    assert result.gave_up > 0, "the simulated mix must produce failures"


def test_retry_mode_improves_the_success_rate(harness):
    """AC-05: the same workload succeeds more often with the policy on."""

    import asyncio

    baseline = asyncio.run(
        harness.run_workload(harness.SimulatedProvider(), requests=60, mode="baseline")
    )
    retried = asyncio.run(
        harness.run_workload(harness.SimulatedProvider(), requests=60, mode="retry")
    )

    assert retried.success_rate > baseline.success_rate
    assert retried.gave_up < baseline.gave_up
    assert retried.total_retries > 0


def test_report_counts_429_500_and_503(harness):
    import asyncio

    result = asyncio.run(
        harness.run_workload(harness.SimulatedProvider(), requests=60, mode="baseline")
    )
    report = harness.render_report([result], dry_run=True)

    assert "429" in report
    assert "500" in report
    assert "503" in report
    assert "Dry run" in report


def test_cli_writes_report_and_json(harness, tmp_path, capsys):
    report_path = tmp_path / "report.md"
    json_path = tmp_path / "report.json"
    exit_code = harness.main(
        [
            "--dry-run",
            "--requests",
            "30",
            "--mode",
            "both",
            "--report",
            str(report_path),
            "--json",
            str(json_path),
        ]
    )
    assert exit_code == 0
    capsys.readouterr()

    report = report_path.read_text(encoding="utf-8")
    assert "Effect of the retry policy" in report

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["dry_run"] is True
    assert [run["mode"] for run in data["runs"]] == ["baseline", "retry"]
    for run in data["runs"]:
        assert 0.0 <= run["success_rate"] <= 1.0
        assert run["p95_latency_ms"] >= run["p50_latency_ms"]
