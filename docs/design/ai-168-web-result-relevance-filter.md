# API Design & Implementation Specs — Check Web Results Actually Answer the Question (AI-168)

> **Ticket:** [AI-168](https://ai03.atlassian.net/browse/AI-168)
> **Epic:** AI-57 — Grounded Web Search
> **Status:** Implemented
> **Repo BE:** `course-qa-agent-be`
> **Target Branch:** `features/Design_WebResultRelevance` + `features/Implementation_WebResultRelevance`

This document records how the backend decides whether a fetched web result
actually answers the question before that result may reach the answer prompt
or become a citation.

---

## 1. Problem

The web search provider (SerpApi) returns pages that match the *words* of a
query, not pages that *answer* it. A question like "C++ là gì?" can return
course-syllabus pages, job postings, or forum threads that mention the phrase
but add nothing. Before AI-168, every fetched page was bundled into the prompt
and could be cited, so an off-topic result degraded the answer and produced a
misleading footnote.

This is a consumption-side problem: all three sources of web material — the
chat answer paths (`code_help`, `docs_plus_web`, `web_search`) and the strict
web-answer path — must reject a result that is not relevant enough.

## 2. Acceptance Criteria Mapping

| Criterion | Acceptance Requirement | Technical Layer & Solution |
|---|---|---|
| **AC-01** | Each web result is scored for relevance to the question before it is added to context | `rag_service.filter_relevant_web_results` scores each `WebResult` with the Cross Encoder `score_text_pair(question, title + content)` |
| **AC-02** | Below-threshold results are dropped and the reason is logged | Results with `score < WEB_RELEVANCE_THRESHOLD` are dropped; only the drop count/scores are logged — never the question, page text or URL |
| **AC-03** | When all results are dropped, fall back to course materials only, with no web citation | `stream_chat` sees an empty list and proceeds without internet citations; `search_web_evidence` raises `WebEvidenceError` ("No usable public web evidence was found.") |
| **AC-04** | The threshold is configurable | `settings.web_relevance_threshold`, env `WEB_RELEVANCE_THRESHOLD`, default `0.35`; `0` disables the filter |
| **AC-05** | Tests cover kept, dropped and all-dropped paths | `tests/services/rag/test_web_relevance_filter.py` (10 tests) |
| **AC-06** | Full backend suite stays green | Verified: 1304 passed, only the 12 pre-existing failures remain |

## 3. Design Decision — Filter at the Consumption Points

The filter does **not** live inside `search_internet`. That function is pure
search: it is shared, heavily monkeypatched in existing tests, and has no
question context on some call sites. Instead:

- `chat_service.stream_chat` filters immediately after each of its three
  `search_internet` calls (`code_help`, `docs_plus_web`, `web_search`).
- `strict_web_service.search_web_evidence` filters **per fetched page**, so a
  fetched URL that fails the relevance gate is not turned into evidence — the
  fetch is not wasted, but the evidence is.

### 3.1 Cold-model degradation

`score_text_pair` loads the Cross Encoder lazily. A cold load takes seconds
(model download into the HuggingFace cache can fail entirely in CI/offline).
The app warms the model at startup (`app/main.py` → `reranker_service.warm_up`),
so the score path is warm in production. When it is not warm:
`filter_relevant_web_results` checks `reranker_service.is_ready()` and **keeps
every result** without scoring, logging that the filter is skipped. This is a
fail-open: a cold model must not eat the answer budget or silently drop
results. `WEB_RELEVANCE_THRESHOLD=0` is an admin's explicit opt-out.

## 4. Configuration

| Key | Default | Meaning |
|---|---|---|
| `WEB_RELEVANCE_THRESHOLD` | `0.35` | Minimum Cross Encoder relevance (`[0, 1]`) for a web result to be kept. `0` keeps everything. |

The default is deliberately low. The threshold filters *off-topic* pages, not
merely less-relevant ones: the retrieval router already handles in-scope
ranking, and the answer model sees only kept results. Raising it risks dropping
the one page that contains the answer.

## 5. Module Changes

| File | Change |
|---|---|
| `app/config/config.py` | `web_relevance_threshold: float` (env `WEB_RELEVANCE_THRESHOLD`) |
| `app/services/rag_service.py` | `filter_relevant_web_results(question, results, *, threshold, score_fn)` — keeps results scoring `>= cutoff`; logs drop count only |
| `app/services/reranker_service.py` | `is_ready()` — true once the model is loaded |
| `app/services/strict_web_service.py` | `search_web_evidence(..., relevance_score_fn)` — filters each fetched page before it becomes `WebEvidence` |
| `app/services/chat_service.py` | Filter applied after `search_internet` in `code_help`, `docs_plus_web` and `web_search` |
| `tests/services/rag/test_web_relevance_filter.py` | New tests: kept / dropped+logged / all-dropped / zero-threshold / scorer failure / settings threshold / cold model skip / warm model default scorer |

## 6. Failure Handling

| Situation | Behaviour |
|---|---|
| Scorer raises | Result is kept; warning logged ("scorer failure must not lose the result") |
| Model cold (not warmed up) | Filter skipped, all results kept, info logged |
| All results dropped (chat path) | Answer generated from course materials only; `used_web_search=False`, no internet citations |
| All pages dropped (strict path) | `WebEvidenceError: No usable public web evidence was found.` (existing fail-closed contract) |
| Result URL unverifiable / body not text / body too large | Dropped as inaccessible before relevance scoring (existing logic) |

## 7. Logging & Privacy

Only branch-level metadata is logged: `Dropped %d of %d web results below the
relevance threshold %.2f.` The question, page title, URL and page content never
appear in the relevance-filter log lines.

## 8. Verification

```bash
# New + related suites
.venv/Scripts/python.exe -m pytest tests/services/rag/test_web_relevance_filter.py \
    tests/services/chat/test_chat_context_flow.py \
    tests/services/chat/test_strict_web_service.py \
    tests/services/chat/test_strict_chat_service.py \
    tests/services/chat/test_web_consent_service.py -q

# Lint on the touched files
.venv/Scripts/python.exe -m ruff check app/config/config.py app/services/chat_service.py \
    app/services/rag_service.py app/services/reranker_service.py app/services/strict_web_service.py \
    tests/services/rag/test_web_relevance_filter.py

# Full suite (expect only the 12 documented pre-existing failures)
.venv/Scripts/python.exe -m pytest -q
```

Result on this machine: **1304 passed, 2 skipped, 12 failed** — the 12 failures
are all pre-existing and reproduce on clean `main` (`tests/eval/...` HuggingFace
cache `PermissionError`, migration-graph tests, `test_decision_service` async
API probe, `test_syllabus_draft_materials`, 3 trailing `test_ticket_router` SLA
escalation tests).