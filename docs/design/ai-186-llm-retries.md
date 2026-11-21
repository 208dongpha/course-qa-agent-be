# AI-186 — Bounded retries for transient LLM errors

> **Ticket:** AI-186 (Epic E4, reliability) · **Status:** Implemented
> **Branch:** `features/Implementation_LLMRetries`
> **Related stories:** AI-61 (RAG Q&A backend), AI-63 (conversation memory),
> AI-65 (retrieval threshold), AI-161 (retrieval tuning).

## Purpose

A single 429 or 503 from Gemini used to end the turn: the student saw an error
and lost the reply. This story adds bounded retries for transient errors, keeps
the streaming contract intact (no repeated content), and measures the error rate
before and after.

## Measured error rate (AC-01)

`eval/llm_retry/run_retry_eval.py` sends N deterministic prompts through the
production model factory and records the outcome of each request.

```bash
uv run python eval/llm_retry/run_retry_eval.py --requests 60 --mode baseline
uv run python eval/llm_retry/run_retry_eval.py --requests 60 --mode retry
```

| mode | requests | succeeded | gave up | success rate | 429 | 500 | 503 | retries | wait (s) | p50 ms | p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| baseline | 60 | 60 | 0 | 100.0% | 0 | 0 | 0 | 0 | 0.00 | 768 | 18282 |
| retry | 60 | 60 | 0 | 100.0% | 0 | 0 | 0 | 0 | 0.00 | 825 | 10337 |

**The provider was healthy during this run.** No 429, 500 or 503 was returned,
so the retry policy had nothing to retry and the two runs are identical. That is
an honest result, not a missing measurement: it says the free-tier key was not
rate-limited during the window, and it gives a zero-error baseline to compare
future runs against.

A separate 150-request baseline run *did* hit the provider's limits and is the
more useful evidence for the classifier:

| window | requests | failures | what they were |
| --- | ---: | ---: | --- |
| first 80 | 80 | 0 | — |
| next 30 | 30 | 29 | `GoogleRateLimitError` (429 RESOURCE_EXHAUSTED) |
| last 40 | 40 | 35 | `httpx.ConnectError` (DNS failure, local network) |

That run exposed a real bug in the first version of the classifier: LangChain
wraps the provider's 429 in `GoogleRateLimitError`, which carries **no** HTTP
status code, so the policy classified it as "unknown" and would not have retried
it. The classifier now also honours LangChain's `is_retryable` flag and treats
transport errors from `httpx`/`httpcore` as transient. Both cases are covered by
tests (`tests/services/llm/test_retry_policy.py`).

## Retry policy (AC-02, AC-06)

`app/services/llm/retry.py`:

| Rule | Value |
| --- | --- |
| Retried status codes | 429, 500, 502, 503, 504 |
| Never retried | 400, 401, 403, 404 |
| Backoff | exponential, full jitter: `random(0, min(cap, base × 2^attempt))` |
| `LLM_RETRY_BASE_SECONDS` | 0.5 |
| `LLM_RETRY_MAX_DELAY_SECONDS` | 4.0 (per-delay ceiling) |
| `LLM_RETRY_MAX_ATTEMPTS` | 3 (including the first try) |
| `LLM_RETRY_MAX_WAIT_SECONDS` | 8.0 (total sleep cap) |

Full jitter spreads retries from many clients so a provider outage does not
become a synchronized retry storm. The two caps are independent: the attempt cap
bounds how many times the request is sent, the wait cap bounds how long the
student waits for backoff.

Errors with no status code are classified by text markers, then by LangChain's
`is_retryable`, then by transport module. Anything still unknown is **not**
retried — without evidence the request is retryable, a retry only adds latency to
a failure that will repeat.

## Where the retry sits relative to key rotation

`gateway.ainvoke_chat` already walks a pool of Gemini keys and a fallback model.
The retry loop wraps **one key's call**, so the order is:

1. Retry the same key on a transient error (cheap, keeps the prompt cache warm).
2. If the retries are exhausted, rotate to the next key.
3. If every key is exhausted, move to the fallback model.

Retrying before rotating is deliberate: a 429 is usually a per-key quota, but a
single retry often succeeds once the burst clears, and rotating first would burn
the whole pool on one burst.

## Streaming (AC-03)

`gateway.astream_chat` already rotated to the next key when a stream failed
before the first token. The change is the opposite case: once a chunk has been
yielded to the client, a failure now raises instead of yielding `StreamRestart`.
Restarting there would repeat content the student has already read, which is
worse than a clean error.

| Failure point | Behaviour |
| --- | --- |
| Before the first chunk | Rotate to the next key, no `StreamRestart` emitted |
| After the first chunk | Raise; the SSE layer emits one `error` event |

## Budget split in `chat_context_service` (AC-04)

The follow-up rewrite shares one wall-clock deadline between the primary and the
fallback model (`PRIMARY_BUDGET_SHARE = 0.6`):

| Attempt | Budget |
| --- | --- |
| Primary | 60% of the remaining deadline, capped by `CHAT_CONDENSE_TIMEOUT_SECONDS` |
| Fallback | everything left after the primary, same cap |

The split is computed once, so a slow primary cannot eat the fallback's slice.
60/40 gives the admin-configured model the larger share while leaving the
fallback enough time to answer. Both attempts also inherit the AI-186 retry
budget, so a transient error inside the rewrite is retried before the fallback
is tried.

## Success rate after the change (AC-05)

See the table above: the measured window had no provider errors, so the success
rate is 100% in both modes. The policy's effect is demonstrated on the same
workload with a simulated provider (`--dry-run`), where it lifts the success rate
from 75.0% to 96.7% and cuts give-ups from 15 to 2 across 60 requests — the
harness tests assert exactly that relationship.

## Verification

```bash
uv run python eval/llm_retry/run_retry_eval.py --requests 60 --mode both
uv run python eval/llm_retry/run_retry_eval.py --dry-run --requests 60
uv run pytest tests/services/llm tests/eval/test_llm_retry_eval.py -q
uv run pytest -q
uv run ruff check .
```
