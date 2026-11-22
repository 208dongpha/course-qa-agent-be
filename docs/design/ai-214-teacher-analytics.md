# AI-214 — Teacher analytics page with three charts (API Design)

> **Ticket:** [AI-214](https://ai03.atlassian.net/browse/AI-214)
> **Priority:** Medium · **Status:** Design
> **Assignee:** Bui Trong Suu
> **Sprint:** Sprint 5 — Optimize
> **Branch:** `features/Design_TeacherAnalytics`
> **Label:** `mentor-feedback`
> **Related stories:** AI-91 (Content Gap analytics), AI-95 (Save & Display Chat History), AI-135 (Answer feedback), AI-185 (Cursor pagination for chat history).

---

## 1. Purpose

A teacher can currently read raw logs in three separate places — the Content Gap
dashboard (AI-91), the ticket list, and the quiz results — but nothing answers
the three questions that decide what to fix next:

1. Is my class asking more or fewer questions over time?
2. Which topics do students ask about most?
3. Are the assistant's answers rated well?

This story adds **one analytics page** for the teacher with three charts, all
read from **real backend aggregates** — never by counting a paginated page on
the client. Below the charts sits an **action-suggestion list** derived from the
same numbers, so the page ends with something to do rather than a wall of charts.

### 1.1 Acceptance criteria (Jira AI-214)

| AC | Requirement | How this design satisfies it |
|---|---|---|
| **AC-01** | The teacher area has an analytics page with three charts: questions over time, topics students ask about most, and answer quality from like/dislike feedback | `GET /api/classes/{id}/analytics` returns three independent aggregate blocks (§2.2); the page renders one chart per block (§7) |
| **AC-02** | Each chart reads from a real backend aggregate, not client-side counting of a partial page | Every number is computed in SQL or from a bounded fetch inside `analytics_service` (§3). The frontend performs **no** counting — it only scales values for drawing (§7.3) |
| **AC-03** | Below the charts, a suggestion list names concrete actions derived from the data | `suggestions[]` is produced by deterministic rules over the aggregates (§6). No AI call |
| **AC-04** | A class with no activity renders an empty state rather than an error | `is_empty: true` with all counters at zero; the endpoint still returns `200` (§2.4) |
| **AC-05** | Charts are readable in both light and dark themes | Every colour is a CSS custom property (`--foreground`, `--border`, `--chart-1..3`) already defined for both themes in `app/globals.css` (§7.4) |
| **AC-06** | Tests cover the aggregate endpoints and the page rendering | 20 backend tests in `tests/test_analytics.py` (§9.1) + 9 frontend unit tests (§9.2) |
| **AC-07** | `npm run build` and `npm test` stay green | Verified in Phase 11 of the plan |

### 1.2 In scope

- One new read-only endpoint `GET /api/classes/{class_id}/analytics`.
- One new service module `app/services/analytics_service.py`.
- One new schema module `app/schemas/analytics.py`.
- A deterministic topic matcher and a deterministic suggestion rule set.
- A benchmark script that decides whether an index is needed.
- A teacher page with three hand-rolled SVG charts and a suggestion list.

### 1.3 Out of scope

- **No database migration.** Every input already exists (§3.1). An index is added
  only if the benchmark in §8 exceeds the threshold.
- No change to `content_gap_service` (AI-91) — the topic matcher here is written
  independently so a change there cannot silently break this page.
- No change to `chat_message` or `chat_session` schema.
- No AI/LLM call anywhere in this feature.
- No per-student drill-down, no export, no scheduled digest (AI-196 owns the
  weekly digest).
- No change to the Content Gap dashboard or the quiz statistics page.

---

## 2. API contract

### 2.1 Request

- **Method:** `GET`
- **URL:** `/api/classes/{class_id}/analytics`
- **Auth:** `Authorization: Bearer <JWT_ACCESS_TOKEN>`
- **Request body:** none

#### Path parameter

| Parameter | Type | Required | Description |
|---|---|:---:|---|
| `class_id` | `UUID` | Yes | The class to aggregate |

#### Query parameters

| Parameter | Type | Required | Default | Validation | Description |
|---|---|:---:|:---:|---|---|
| `days` | `integer` | No | `30` | one of `7`, `30`, `90` | Size of the trailing window |

`days` is a closed set rather than a free integer so the chart never has to
render an arbitrary number of points and the cache key stays bounded.

### 2.2 Success response

**Status:** `200 OK` · **Schema:** `ClassAnalyticsRead`

```json
{
  "class_id": "3f2b1a4c-5d6e-4f70-8a9b-0c1d2e3f4a5b",
  "generated_at": "2026-11-22T10:00:00+00:00",
  "window": {
    "days": 30,
    "from": "2026-10-23T10:00:00+00:00",
    "to": "2026-11-22T10:00:00+00:00"
  },
  "is_empty": false,
  "totals": {
    "questions": 412,
    "answers": 412,
    "distinct_students": 37,
    "enrolled_students": 45,
    "web_fallback_answers": 58
  },
  "questions_over_time": {
    "granularity": "day",
    "points": [
      { "date": "2026-10-23", "questions": 12, "answers": 12 },
      { "date": "2026-10-24", "questions": 0,  "answers": 0  },
      { "date": "2026-10-25", "questions": 9,  "answers": 9  }
    ]
  },
  "top_topics": {
    "matched_questions": 355,
    "unmatched_questions": 57,
    "items": [
      {
        "category_id": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
        "name": "Pointers",
        "questions": 64,
        "share": 0.18,
        "not_helpful": 9
      }
    ]
  },
  "answer_quality": {
    "helpful": 71,
    "not_helpful": 17,
    "no_feedback": 324,
    "helpful_rate": 0.807,
    "by_topic": [
      {
        "category_id": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
        "name": "Pointers",
        "helpful": 12,
        "not_helpful": 9,
        "helpful_rate": 0.571
      }
    ]
  },
  "suggestions": [
    {
      "code": "ADD_MATERIAL",
      "severity": "high",
      "topic": "Pointers",
      "message": "64 câu hỏi về Pointers nhưng 41% câu trả lời phải dùng web — nên bổ sung tài liệu.",
      "metric": 64
    }
  ]
}
```

#### Field notes

| Field | Meaning |
|---|---|
| `window.from` / `window.to` | The exact bounds used. `from = to - days`, so a client can label the chart without recomputing |
| `is_empty` | `true` when `totals.questions == 0`. The page renders an empty state, not an error (AC-04) |
| `questions_over_time.points` | **One entry per day in the window**, including days with zero activity. The backend fills the gaps (§3.4) |
| `top_topics.matched_questions` | Questions the matcher could attribute to a category |
| `top_topics.unmatched_questions` | Questions it could not. Exposed so the UI can warn when coverage is low (§4.4) |
| `answer_quality.no_feedback` | Answers with no rating. Kept separate so `helpful_rate` is not diluted |
| `suggestions[].metric` | The number the rule fired on, so the UI can sort and the teacher can verify |

### 2.3 Error responses

| Code | Condition | Body |
|---|---|---|
| `401` | Missing or invalid token | standard auth error |
| `403` | Caller is not an admin, the primary trainer, or a co-trainer of this class | `{"detail": "Only an admin or one of this class' trainers can change its configuration."}` (raised by `_require_class_teacher`) |
| `404` | Class does not exist | `{"detail": "Class not found."}` |
| `422` | `days` is not one of `7`, `30`, `90` | `{"detail": "days must be one of [7, 30, 90]."}` |

> An `ARCHIVED` class is **not** rejected. `_require_class_teacher` delegates to
> `course_service.get_class()`, which does not filter on `status`, so a trainer
> of an archived class still reads its analytics (`200`). This matches the
> sibling `content_gaps` endpoint, which uses the same guard. Verified against
> the running code in Phase 4.1: trainer → `200`, admin → `200`.

### 2.4 Empty class

An empty class is **not** an error. The endpoint returns `200` with:

```json
{
  "is_empty": true,
  "totals": { "questions": 0, "answers": 0, "distinct_students": 0,
              "enrolled_students": 45, "web_fallback_answers": 0 },
  "questions_over_time": { "granularity": "day", "points": [ /* one zero point per day */ ] },
  "top_topics": { "matched_questions": 0, "unmatched_questions": 0, "items": [] },
  "answer_quality": { "helpful": 0, "not_helpful": 0, "no_feedback": 0,
                      "helpful_rate": 0.0, "by_topic": [] },
  "suggestions": []
}
```

`enrolled_students` still reports the real roster size, because "45 students
enrolled, none have asked anything" is exactly the signal the teacher needs.

### 2.5 Row-level security

Every query is filtered by `ChatSession.class_id == class_id` before any
aggregation. The class is resolved through `_require_class_teacher`, which
already enforces admin / primary-trainer / co-trainer membership
(`app/routers/class_config.py:38`). A trainer of class A cannot read class B:
the `class_id` filter is part of the same `WHERE` clause, not a post-filter.

---

## 3. Data sources

### 3.1 Every number maps to an existing column

Verified against the running PostgreSQL instance on 2026-11-22.

| Output | Source | Notes |
|---|---|---|
| `questions` | `chat_message` where `role = 'USER'` | |
| `answers` | `chat_message` where `role = 'ASSISTANT'` | |
| `web_fallback_answers` | `chat_message.used_web_search = true` and `role = 'ASSISTANT'` | |
| `helpful` / `not_helpful` | `chat_message.feedback` | `CHECK feedback IN ('helpful','not_helpful')` |
| `no_feedback` | `chat_message.feedback IS NULL` | |
| `questions_over_time` | `date(chat_message.created_at)` | |
| `distinct_students` | `COUNT(DISTINCT chat_session.user_id)` | |
| `enrolled_students` | `enrollment` where `status = 'ACTIVE'` | |
| `top_topics` | `class_category` + `chat_message.content` | heuristic, §4 |
| `by_topic` | `chat_message.feedback` + `parent_message_id` walk | §3.6 |

**No new column is required.** `chat_message` today:

```
id, session_id, role, content, feedback, parent_message_id, used_web_search,
citations, suggested_questions, excluded_from_context, thinking_ms, trace, created_at
```

There is **no** `category_id` on `chat_message`. That is the single hardest
constraint in this story and the reason §4 exists.

### 3.2 Why not add `category_id` to `chat_message`

| Option | Cost | Verdict |
|---|---|---|
| Add `category_id` to `chat_message` | Migration + a write-path change in `chat_service` (owned by another member) + backfill for existing rows | Rejected — touches the chat hot path for a read-only page |
| Reuse `content_gap_service._match_category_for_question` | No migration, but couples this page to a private function in another member's module | Rejected — a refactor there would silently break this page |
| **Independent token matcher in `analytics_service`** | No migration, no coupling, ~30 lines | **Chosen** |

### 3.3 `ClassCategory.status` — do not filter it

`class_category.status` has two live values:

| Value | Written by |
|---|---|
| `active` | `category_service.create_category()` — created by hand |
| `auto_generated` | `category_service.generate_categories_from_materials()` — synthesised from the class materials |

`category_service.list_categories()` — the query the existing UI uses — applies
**no status filter**. Filtering on `active` here would hide every
auto-generated topic and make the chart look empty on most classes.

**Decision: load every category of the class, no status filter.**

### 3.4 Gap filling belongs in the backend

`GROUP BY date(created_at)` returns only the days that have rows. If the
frontend drew a line through those points directly, it would connect 23 Oct to
25 Oct with a straight line and the chart would imply continuous activity
through a day with none.

The service therefore walks the window day by day and emits a zero point for
every missing date. The client receives a dense series and draws it as-is.

### 3.5 Counts use `case(...)`, not `filter()`

The test suite runs on **SQLite** (`TEST_DB_URL = "sqlite://"`), which does not
support `func.count().filter(...)`. Conditional sums are written as:

```python
func.sum(case((ChatMessage.role == "USER", 1), else_=0))
```

This is portable to PostgreSQL and produces the same plan.

### 3.6 Feedback attribution needs a two-hop walk

Feedback lives on the **ASSISTANT** message; the topic lives on the **USER**
message that opened the turn. One hop is not enough.

`app/models/chat.py:122-144` (`ChatMessage.original_question`) documents why:

> Consented web answers are threaded under the course answer they extend, so
> their parent is an ASSISTANT message. Walk one extra hop to the USER prompt
> that started the turn.

So a web-consent answer has `parent_message_id → ASSISTANT → USER`. Reading only
the immediate parent would drop every feedback on a web answer out of
`by_topic` — precisely the group most likely to be rated badly.

The service loads `id`, `role`, `feedback`, `parent_message_id` for **all**
messages in the window, builds two lookup maps, and resolves the USER message
with the same two-hop rule as `original_question`.

---

## 4. Topic attribution heuristic

### 4.1 Algorithm

```
tokens(text)  = lowercase, non-alphanumeric → space, split,
                drop tokens of length ≤ 1 and drop stopwords
score(q, cat) = |tokens(q) ∩ tokens(cat.name)|
```

For each question, the category with the highest score wins. Ties are broken by:

1. **Child before parent** — a sub-topic is more specific than its group.
2. **Longer name** — a longer name carries more matched tokens.

If no category scores above zero, the question is **unmatched**. It is counted
in `unmatched_questions` and never assigned to a guessed category.

### 4.2 Stopwords

A deliberately small list, because an aggressive list would strip the very words
that identify a topic:

```
của và là có cho trong khi như thế nào gì tại sao cách để với một các những
the a an is are how what why when which to of in on for and or do does can
```

### 4.3 Why not exact substring match

`content_gap_service` tries an exact full-name match first. That works when a
category is named "Pointers" and the student writes "pointers". It fails on
Vietnamese inflection and on multi-word names, and it silently returns the first
match rather than the best one. Token overlap handles both, at the cost of being
slightly looser — which is why §4.4 exists.

### 4.4 The heuristic is disclosed, not hidden

The response always carries `matched_questions` and `unmatched_questions`. The
page shows a notice when coverage falls below 50%:

> "Chỉ 43% câu hỏi được gán chủ đề tự động — số liệu theo chủ đề chỉ mang tính tham khảo."

This is the honest presentation of a heuristic. The chart is never labelled as
an exact count, and no suggestion fires on a topic whose sample is too small
(§6).

### 4.5 Known limits

| Limit | Consequence |
|---|---|
| A question naming two topics is attributed to one | Counts are per-question, not per-mention |
| A question using a synonym of the category name is unmatched | Reported in `unmatched_questions`, not guessed |
| A class with no categories has 100% unmatched | `top_topics.items` is empty; the UI shows "Chưa có chủ đề" |
| Vietnamese diacritics are not normalised | "con trỏ" and "con tro" are different tokens. Acceptable: categories and questions come from the same course vocabulary |

---

## 5. Index strategy

### 5.1 Current indexes (measured on the running database)

```
chat_message:
  chat_message_pkey            btree (id)
  ix_chat_message_session_id   btree (session_id)

chat_session:
  chat_session_pkey                    btree (id)
  ix_chat_session_class_id             btree (class_id)
  ix_chat_session_is_pinned            btree (is_pinned)
  ix_chat_session_user_id              btree (user_id)
  ix_chat_session_user_pinned_pinned_at btree (user_id, is_pinned, pinned_at, id)
  ix_chat_session_user_pinned_updated   btree (user_id, is_pinned, updated_at, id)

class_category:
  class_category_pkey          btree (id)
  ix_class_category_class_id   btree (class_id)
  ix_class_category_parent_id  btree (parent_id)

enrollment:
  enrollment_pkey              btree (id)
  ix_enrollment_class_id       btree (class_id)
  ix_enrollment_student_id     btree (student_id)
  uq_enrollment_class_student  btree (class_id, student_id)
```

### 5.2 Query shape

Every aggregate starts from the same narrowing step:

```sql
WHERE session_id IN (SELECT id FROM chat_session WHERE class_id = :cid)
  AND created_at >= :since
```

`ix_chat_session_class_id` resolves the subquery; `ix_chat_message_session_id`
resolves the `IN`. The remaining work is a filter on `created_at` and a
`GROUP BY date(created_at)`.

### 5.3 There is no index on `chat_message.created_at`

This is the one real risk. With a class of a few thousand messages the filter is
cheap; at tens of thousands it is a scan of every message in the class.

**Decision: no index in this story by default.** The benchmark in §8 measures
the real cost. An index is added only if p95 exceeds **500 ms**:

```sql
CREATE INDEX ix_chat_message_session_created
    ON chat_message (session_id, created_at);
```

If that becomes necessary it is a **separate migration** (`0057`), and the
revision number must be coordinated with AI-205 (skill profile), which is also
adding a migration in this sprint.

### 5.4 Why not precompute

A materialised summary table would make the page instant, but it needs a
refresh trigger on every chat turn — a write-path change in `chat_service`,
owned by another member, for a page opened rarely. Not worth it at this scale.

---

## 6. Suggestion rules

Deterministic, no AI. Thresholds are chosen so a suggestion never fires on a
sample too small to act on.

| Code | Condition | Severity | Message |
|---|---|---|---|
| `ADD_MATERIAL` | topic has `questions >= 10` **and** its web-fallback ratio `>= 0.30` | `high` | "{n} câu hỏi về {topic} nhưng {p}% câu trả lời phải dùng web — nên bổ sung tài liệu." |
| `REVIEW_ANSWERS` | topic has `(helpful + not_helpful) >= 5` **and** `helpful_rate < 0.60` | `high` | "Chất lượng trả lời về {topic} chỉ đạt {p}% hài lòng trên {n} đánh giá." |
| `LOW_ENGAGEMENT` | `enrolled_students > 0` **and** `distinct_students < 0.3 × enrolled_students` | `medium` | "Chỉ {n}/{m} sinh viên đã dùng trợ lý trong {days} ngày." |
| `NO_ACTIVITY` | `questions == 0` | — | No suggestion. `is_empty: true` and the page shows an empty state |

### 6.1 Why these thresholds

| Threshold | Reasoning |
|---|---|
| `questions >= 10` | Below ten questions a "topic" is one student's curiosity, not a gap in the material |
| web ratio `>= 0.30` | A third of answers falling back to the web is enough to justify writing material; below that the existing notes mostly cover it |
| `rated >= 5` | A single dislike on one answer is noise. Five ratings is the smallest sample where a rate is meaningful |
| `helpful_rate < 0.60` | Below 60% the majority of ratings are negative |
| `distinct < 30% of enrolled` | If fewer than a third of the roster has ever used the assistant, the problem is adoption, not content |

### 6.2 Ordering and cap

- Sorted by severity (`high` before `medium`), then by `metric` descending.
- **Capped at 5.** A list of twenty suggestions is a list nobody reads.
- No suggestion matches → `suggestions: []` and the page shows
  "Chưa có gợi ý — lớp đang ổn."

### 6.3 Why not AI

The mentor's ask is "a suggestion list naming concrete actions derived from the
data". A rule that says *"64 questions about Pointers, 41% answered from the web"*
is verifiable by the teacher against the same chart. An LLM-written paragraph
would be unverifiable, cost a call per page load, and could contradict the chart
beside it.

---

## 7. Frontend design

### 7.1 Why one endpoint, not three

AC-06 says "aggregate endpoint**s**". Three separate endpoints were considered:

| | One `/analytics` | Three endpoints |
|---|---|---|
| Round trips | 1 | 3 |
| Consistency | One snapshot | Three snapshots taken at different instants |
| Empty state | One `is_empty` flag | Three flags to reconcile |
| Testing | One endpoint, three block assertions | Three endpoints |

**One endpoint.** AC-06 is satisfied by testing **each aggregate block
separately** inside `tests/test_analytics.py` (every block has its own
correct/incorrect assertions), plus an integration test over the whole payload.

### 7.2 Why hand-rolled SVG

`package.json` has **no** chart library (no recharts, d3, nivo, apex, victory).
Adding one is a team-wide dependency change for a single page.

The three charts are simple enough to draw directly:

| Chart | Technique |
|---|---|
| Questions over time | `<polyline>` in a `viewBox="0 0 100 100"` with `preserveAspectRatio="none"` — responsive without measuring the container |
| Top topics | Horizontal bars as `<div>` with `width: {share * 100}%` — no SVG needed, and Vietnamese topic names stay readable |
| Answer quality | `<circle>` with `stroke-dasharray` for a three-segment donut |

`viewBox` + `preserveAspectRatio="none"` avoids a `ResizeObserver` and therefore
avoids layout shift on first paint.

### 7.3 The client never counts

The only client-side arithmetic is **scaling for drawing**: `value / max` to
place a point on the SVG. No chart sums, filters, or re-groups the data. This is
the concrete meaning of AC-02 — the numbers on screen are the numbers the
backend returned.

### 7.4 Dark theme

`app/globals.css` defines both themes. The chart uses only existing variables:

| Element | Variable |
|---|---|
| Questions line | `--foreground` |
| Answers line | `--muted-foreground` |
| Grid / axis | `--border` |
| Donut segments | `--chart-1`, `--chart-2`, `--chart-3` |
| Card surface | `--card` |

Both `.dark` and the light root define all of these, so AC-05 is satisfied by
construction rather than by a second colour set.

> **Note on verification:** the app is effectively light-only today — only eight
> `dark:` utilities exist across the whole frontend. AC-05 is therefore verified
> by toggling `.dark` on `<html>` in DevTools, not by a theme switcher in the UI.

### 7.5 Accessibility

- Each chart is `role="img"` with an `aria-label` stating what it shows.
- Each chart also renders a `sr-only` `<table>` with the same numbers, so a
  screen-reader user gets the data rather than a description of a picture.
- The suggestion list is a `<ul>`; severity is text ("Ưu tiên cao"), not colour
  alone.
- The `7 / 30 / 90` selector is a radio group, not three buttons with no state.

---

## 8. Benchmark (decides §5.3)

Measured with `scripts/benchmark_analytics.py` against the local PostgreSQL
instance, 20 iterations per scenario after 3 warm-up runs. The script seeds one
throwaway class with 200 sessions × 25 turns (5,000 messages) and 8 categories,
then deletes the rows.

| Scenario | Messages | Median | p95 | Decision |
|---|---:|---:|---:|---|
| `days=30` | 2,140 | 111.35 ms | 225.81 ms | Record, no index |
| `days=90` | 5,000 | 220.57 ms | 408.29 ms | Record, no index |

**Environment:** PostgreSQL 16.15 (x86_64-pc-linux-musl), local instance,
`DATABASE_URL` from `.env`. A second run with 30 iterations reproduced the same
band (30 d: median 108.09 ms / p95 263.07 ms; 90 d: median 217.89 ms / p95
357.34 ms), so the numbers are stable rather than a one-off.

**Decision rule**

| p95 | Action |
|---|---|
| `< 200 ms` | Ship as-is. No migration |
| `200–500 ms` | Record the number; open a follow-up issue. No index in this story |
| `> 500 ms` | Add `0057_analytics_message_index` with `(session_id, created_at)`, after coordinating the revision number with AI-205 |

**Outcome: the 200–500 ms band.** Both windows land between 200 ms and 500 ms,
so this story ships **without a migration**. The existing
`ix_chat_message_session_id` is enough for the plan PostgreSQL picks — `EXPLAIN
(ANALYZE)` on the totals query shows a `Bitmap Index Scan on
ix_chat_message_session_id` with `created_at` applied as a filter, and the
whole query runs in 0.29 ms on the seeded volume. The remaining cost is the
Python-side work (topic matching over every USER message plus the message-graph
walk), not the database.

A follow-up issue should cover the two options that would actually move the
needle:

1. Add `(session_id, created_at)` to `chat_message` so the window filter is
   answered by the index instead of a recheck.
2. Push topic attribution into SQL, or cache the aggregate per
   `(class_id, days)` the way `content_gap_service` caches its dashboard.

Neither belongs in AI-214: the page is a teacher-facing report opened
occasionally, and 400 ms at the 90-day window is well inside an acceptable
first-paint budget.

---

## 9. Test plan

### 9.1 Backend — `tests/test_analytics.py` (20 tests)

| # | Test | AC |
|---|---|---|
| 1 | `test_analytics_unauthenticated_returns_401` | — |
| 2 | `test_analytics_requires_class_teacher` | — |
| 3 | `test_analytics_unknown_class_returns_404` | — |
| 4 | `test_analytics_rejects_invalid_days` | — |
| 5 | `test_analytics_empty_class_returns_is_empty` | AC-04 |
| 6 | `test_questions_over_time_has_one_point_per_day` | AC-01/02 |
| 7 | `test_questions_over_time_counts_only_window` | AC-02 |
| 8 | `test_top_topics_matches_category_by_name` | AC-01/02 |
| 9 | `test_top_topics_reports_unmatched` | AC-02 |
| 10 | `test_top_topics_share_sums_to_matched` | AC-02 |
| 11 | `test_answer_quality_counts_feedback` | AC-01 |
| 12 | `test_answer_quality_attributes_feedback_to_parent_topic` | AC-02 |
| 13 | `test_answer_quality_walks_two_hops_for_web_answers` | AC-02 |
| 14 | `test_answer_quality_helpful_rate_rounding` | AC-02 |
| 15 | `test_suggestion_add_material_when_web_ratio_high` | AC-03 |
| 16 | `test_suggestion_review_answers_when_rate_low` | AC-03 |
| 17 | `test_suggestion_low_engagement` | AC-03 |
| 18 | `test_suggestions_capped_at_five` | AC-03 |
| 19 | `test_suggestions_sorted_by_severity_then_metric` | AC-03 |
| 20 | `test_match_topic_prefers_child_category` | §4.1 |

Plus `test_analytics_does_not_leak_other_class` for RLS (§2.5).

### 9.2 Frontend

| File | Cases |
|---|---|
| `lib/analytics-api.test.ts` | URL built with `days`; `401` raises `sessionExpiredError`; `403` raises with `detail` |
| `lib/analytics-transform.test.ts` | `bucketSeries` downsamples 90 → ≤30 without changing the total; 5 points returned unchanged; `normalize` all-zero stays zero (no `NaN`); `normalize([0,10,5])` → `[0,1,0.5]`; `topTopics` slices; `isTopicCoverageLow` threshold |

### 9.3 Baseline

Full backend suite on `main` = `f844974`:

```
2 failed, 1357 passed, 5 skipped
```

Both failures are pre-existing and unrelated:

- `tests/quizzes/test_quiz_generator.py::test_blueprint_availability_service_and_endpoint`
- `tests/quizzes/test_quiz_results_router.py::test_student_class_quiz_list_summarizes_own_attempts`

**DoD: no new failure.** `ruff check .` must stay clean.

---

## 10. Sequence

```
Teacher opens the Analytics tab
  │
  └─ GET /api/classes/{id}/analytics?days=30
        │
        ▼
  _require_class_teacher(db, user, class_id)
        │  404 if missing/archived, 403 if not admin/trainer
        ▼
  analytics_service.build_class_analytics(db, clazz, days)
        ├─ _aggregate_totals()          → 1 conditional-sum query + 2 counts
        ├─ _aggregate_questions_over_time() → GROUP BY day, then gap-fill
        ├─ _load_categories()           → every category, no status filter
        ├─ _load_user_messages()        → id + content only
        ├─ _match_all_topics()          → token overlap per question
        ├─ _aggregate_top_topics()      → counts, share, unmatched
        ├─ _aggregate_answer_quality()  → feedback + two-hop topic walk
        └─ _build_suggestions()         → deterministic rules, cap 5
        │
        ▼
  ClassAnalyticsRead → JSON
        │
        ▼
  analyticsApi.getClassAnalytics(classId, days)
        └─ bucketSeries / normalize / topTopics  (scaling only, no counting)
              └─ 3 charts + suggestion list
```

---

## 11. Access control

| Role | Can read |
|---|---|
| `ADMIN` | Any class |
| `TRAINER` (primary) | Own classes |
| `TRAINER` (co-trainer) | Classes they co-teach |
| `STUDENT` | **No** — `403` |
| `TEACHING_ASSISTANT` | **No** — `403` |

Enforced by `_require_class_teacher` (`app/routers/class_config.py:38`), already
used by `categories`, `content_gaps`, `question_bank`, and `skills`. No new
authorisation code is written.

---

## 12. Backward compatibility

| Concern | Guarantee |
|---|---|
| Existing endpoints | None touched. `analytics` is a new router |
| Database | No schema change, no data change. An index only if §8 demands it |
| `content_gap_service` | Not imported, not modified |
| `chat_service` | Not modified — no write-path change |
| Frontend | One new page and one new tab entry; no existing component edited |
| `app/main.py` | Two added lines (import + `include_router`), nothing else |
| Teacher `layout.tsx` | One added line in the `tabs` array |

---

## 13. Open questions

| # | Question | Default if unanswered |
|---|---|---|
| 1 | Should `days` allow an arbitrary integer? | No — closed set `{7, 30, 90}` keeps the chart and cache bounded |
| 2 | Should the page show a per-student breakdown? | No — out of scope; AI-205 owns the per-student skill profile |
| 3 | Should suggestions be dismissible? | No — they are derived, not stored. Dismissal would need a table |
| 4 | Should the topic matcher normalise Vietnamese diacritics? | No — categories and questions share the course vocabulary. Revisit if `unmatched_questions` stays high in practice |
