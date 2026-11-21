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
| **AC-01** | Each web result is scored for relevance to the question before it is added to context | `web_relevance_service.judge_web_results` sends every candidate to one LLM judge call and keeps only the pages it names |
| **AC-02** | Below-threshold results are dropped and the reason is logged | Pages the judge does not name are dropped; only the drop count is logged — never the question, page text or URL |
| **AC-03** | When all results are dropped, fall back to course materials only, with no web citation | `stream_chat` sees an empty list and proceeds without internet citations; `search_web_evidence` raises `WebEvidenceError` ("No usable public web evidence was found.") |
| **AC-04** | The threshold is configurable | `WEB_RELEVANCE_JUDGE_ENABLED` turns the judge on/off; `WEB_RELEVANCE_THRESHOLD` configures the Cross Encoder fallback |
| **AC-05** | Tests cover kept, dropped and all-dropped paths | `tests/services/rag/test_web_relevance_judge.py` (10 tests) + `test_web_relevance_filter.py` (10 tests) |
| **AC-06** | Full backend suite stays green | Verified: 1314 passed, only the pre-existing failures remain |

## 3. Design Decision — LLM Judge at the Consumption Points

The first implementation scored each `WebResult` with the Cross Encoder
(`score_text_pair`). Real-world probing (24 real SerpApi results) showed the
model scores **lexical overlap, not meaning**:

| Probe | Cross Encoder score | Meaning |
|---|---|---|
| "pointer là gì" → Pointer (dog breed) | 1.000 | false positive — perfectly kept |
| "Cách khai báo mảng trong Java" → Java array page | 0.002 | false negative — dropped |
| "Cấp phát bộ nhớ động trong C" → C malloc page | 0.042 | false negative — dropped |
| "Con trỏ trong C++" vs "con trỏ chuột bị mất" | 0.289 kept | mouse page leaks in |

No threshold fixes this: the model compares words, so a low threshold lets the
mouse page through and a high threshold drops the page that contains the answer.
So AI-168 uses one **LLM judge call** instead: every candidate page (title +
600-char excerpt) is submitted with the question, and the judge returns
`{"relevant": ["S1", "S3"]}`. The verdict is authoritative — the Cross Encoder
remains only as the fallback when `WEB_RELEVANCE_JUDGE_ENABLED=false`.

The filter does **not** live inside `search_internet`. That function is pure
search: it is shared, heavily monkeypatched in existing tests, and has no
question context on some call sites. Instead:

- `chat_service.stream_chat` filters immediately after each of its three
  `search_internet` calls (`code_help`, `docs_plus_web`, `web_search`).
- `strict_web_service.search_web_evidence` filters **per fetched page**, so a
  fetched URL that fails the relevance gate is not turned into evidence — the
  fetch is not wasted, but the evidence is.

### 3.1 Judge reliability

The judge call is wrapped with `WEB_RELEVANCE_JUDGE_TIMEOUT_SECONDS` (default
8s) and `allow_fallback=False` (the judge model is already the cheapest one; a
fallback chain just adds latency). On a provider error, timeout or unparseable
reply the judge **fails open**: every result is kept and a warning is logged,
because losing the only usable source is worse than showing an extra one.

### 3.2 Cold Cross Encoder degradation

The Cross Encoder fallback loads lazily; a cold load takes seconds and can fail
entirely (Windows `PermissionError` on `C:\Users\Gnurt\.cache\huggingface`).
`filter_relevant_web_results` checks `reranker_service.is_ready()` and **keeps
every result** without scoring when the model is cold, so a cold model cannot
eat the answer budget.

## 4. Configuration

| Key | Default | Meaning |
|---|---|---|
| `WEB_RELEVANCE_JUDGE_ENABLED` | `true` | Use the LLM judge as the relevance gate. `false` falls back to the Cross Encoder. |
| `WEB_RELEVANCE_JUDGE_MODEL` | `models/gemini-3.5-flash-lite` | Model performing the judge call (already the cheapest available). |
| `WEB_RELEVANCE_JUDGE_TIMEOUT_SECONDS` | `8.0` | Deadline for one judge call; on expiry the judge fails open. |
| `WEB_RELEVANCE_THRESHOLD` | `0.10` | Cross Encoder cutoff used only when the judge is disabled. `0` keeps everything. |

The Cross Encoder default is deliberately low — the threshold filters
*off-topic* pages, not merely less-relevant ones, and raising it risks dropping
the one page that contains the answer (see the probe table in §3).

## 5. Module Changes

| File | Change |
|---|---|
| `app/config/config.py` | `web_relevance_judge_enabled`, `web_relevance_judge_model`, `web_relevance_judge_timeout_seconds`, `web_relevance_threshold` |
| `app/config/prompts/web_relevance.yaml` | `web-relevance-judge-prompt` — judges meaning, lists the "con trỏ" / "pointer" / "array" traps |
| `app/services/web_relevance_service.py` | `judge_web_results(question, results, *, db, judge_fn)` — one LLM call, keeps the named ids, fails open |
| `app/services/rag_service.py` | `filter_relevant_web_results(...)` — Cross Encoder fallback, used when the judge is disabled |
| `app/services/reranker_service.py` | `is_ready()` — true once the model is loaded |
| `app/services/strict_web_service.py` | `search_web_evidence(..., relevance_score_fn)` — filters each fetched page before it becomes `WebEvidence` |
| `app/services/chat_service.py` | `judge_web_results` applied after `search_internet` in `code_help`, `docs_plus_web` and `web_search` |
| `tests/services/rag/test_web_relevance_judge.py` | New tests: kept / all-dropped / judge failure / disabled fallback / empty input / logged count / reply parsing / candidate rendering |
| `tests/services/rag/test_web_relevance_filter.py` | Cross Encoder fallback tests (kept / dropped+logged / zero-threshold / scorer failure / cold model) |

## 6. Failure Handling

| Situation | Behaviour |
|---|---|
| Judge call errors / times out / replies unparseably | All results kept, warning logged ("judge failed; keeping all N results") |
| Judge disabled (`WEB_RELEVANCE_JUDGE_ENABLED=false`) | Cross Encoder fallback runs instead |
| Cross Encoder scorer raises | Result is kept; warning logged ("scorer failure must not lose the result") |
| Cross Encoder cold (not warmed up) | Fallback skipped, all results kept, info logged |
| All results dropped (chat path) | Answer generated from course materials only; `used_web_search=False`, no internet citations |
| All pages dropped (strict path) | `WebEvidenceError: No usable public web evidence was found.` (existing fail-closed contract) |
| Result URL unverifiable / body not text / body too large | Dropped as inaccessible before relevance scoring (existing logic) |

## 7. Logging & Privacy

Only branch-level metadata is logged: `Web relevance judge dropped %d of %d
results.` The question, page title, URL and page content never appear in the
relevance log lines — the judge prompt carries them, the log does not.

## 8. Verification

```bash
# New + related suites
.venv/Scripts/python.exe -m pytest tests/services/rag/test_web_relevance_judge.py \
    tests/services/rag/test_web_relevance_filter.py tests/services/chat -q

# Lint on the touched files
.venv/Scripts/python.exe -m ruff check app/config/config.py app/services/chat_service.py \
    app/services/rag_service.py app/services/reranker_service.py \
    app/services/strict_web_service.py app/services/web_relevance_service.py \
    tests/services/rag/test_web_relevance_judge.py

# Full suite (expect only the documented pre-existing failures)
.venv/Scripts/python.exe -m pytest -q
```

### 8.1 Real-world validation

Run against live SerpApi and the live judge model (`gemini-3.5-flash-lite`):

| Question | Result |
|---|---|
| "Con trỏ trong C++ là gì?" (3 real C++ pages) | 3/3 kept |
| "pointer là gì" (dog breed, Pointer Pointer, Pointer) | 0/3 kept |
| "Cách khai báo mảng trong Java" | 3/3 kept |
| "Đệ quy là gì?" | 3/3 kept |
| "Cấp phát bộ nhớ động trong C" | 3/3 kept |

Mixed candidate set (C++ pointer + mouse cursor + dog breed + C++ basics):

| Question | Kept |
|---|---|
| "Con trỏ trong C++ là gì?" | the two C++ pages; mouse cursor and dog breed dropped |
| "Làm sao hiện lại con trỏ chuột bị mất?" | the mouse-cursor page only |

The same set under the Cross Encoder scored the dog-breed page 1.000 and the
mouse-cursor page 0.289 — both kept. The judge separates them in both
directions, which no threshold could.