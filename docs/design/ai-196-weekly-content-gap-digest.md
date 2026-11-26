# AI-196 — Weekly content gap digest, split by Unit

> **Ticket:** AI-196 (Epic E6, content gap) · **Status:** Implemented
> **Branch:** `features/Implementation_WeeklyContentGapDigest`
> **Related stories:** AI-91 (content gap dashboard), AI-133 (syllabus units),
> AI-166 (per-unit materials).

## Purpose

The 30-day dashboard answers "what is weak right now". It cannot answer the
question a teacher actually asks when planning next week: *which unit is weak
this week, and is it better or worse than last week?* A 30-day window hides a
spike that started three days ago and cannot show a week-over-week trend at all.

This story adds a separate digest: a short, configurable window, grouped by
syllabus Unit, with each unit's counts compared against the previous window.

## A separate window (AC-01, AC-06)

| | Dashboard (AI-91) | Digest (AI-196) |
| --- | --- | --- |
| Window | 30 days, hardcoded | `CONTENT_GAP_DIGEST_WINDOW_DAYS`, default 7 |
| Grouping | `ClassCategory` taxonomy | `SyllabusUnit` |
| Storage | in-memory cache, recomputed | DB rows, stored snapshot |
| Comparison | none | previous window, same length |

The window ends at midnight UTC of today and is exclusive at both ends, so a
digest never counts a partial day. The previous window is the same length
immediately before it, which is what makes the delta a true week-over-week
comparison rather than "this week vs some other span".

## Per-unit counts and delta (AC-02, AC-03)

Each stored row carries the unit's question count, distinct student count, web
fallback count, and the same three numbers for the previous window. The delta is
computed on read from those stored inputs, so it can never drift from them.

**Attribution is a hybrid, because no cheaper path exists.** Chunk payloads in
Qdrant do not carry a unit number (`build_qdrant_payload` emits only
`document_id`, `class_id`, `file_name`, `file_type`), and citations expose only
`document_id`, not a unit. So a turn is attributed by:

1. **Cited document link** — if the answer cited a document explicitly linked to
   a unit (`Document.syllabus_unit_number`), that unit wins. This is the exact
   signal, but it only covers materials a teacher attached to a specific unit.
2. **Title token overlap** — otherwise the question text is matched against
   `SyllabusUnit.unit_title`, reusing the token-overlap approach from
   `_match_category_for_question`.

Unlike the category matcher, this never falls back to the first unit. An
unmatched question lands in an **Unassigned** bucket, so the totals still add up
and unit 1 is not inflated by every question the matcher could not place.

Every syllabus unit gets a row even at zero questions: a teacher needs to see
which units are quiet as much as which are loud.

## Scheduled and on demand (AC-04)

| Trigger | Path |
| --- | --- |
| Scheduled | `_generate_content_gap_digests_periodically` in `app/main.py`, every `CONTENT_GAP_DIGEST_INTERVAL_SECONDS` |
| On demand (read) | `GET /api/classes/{class_id}/content-gaps/digest` |
| On demand (regenerate) | `POST /api/classes/{class_id}/content-gaps/digest/refresh` |

The scheduled pass follows the existing `_expire_tickets_periodically` pattern:
sleep first, work second, offload the blocking DB work with
`asyncio.to_thread`, and swallow a failing pass so the loop survives. It only
generates windows that are not already stored, so running it hourly is cheap.

Generation is **idempotent per (class, window)**: regenerating replaces the
stored rows for that window instead of duplicating them. That is what makes both
the scheduler and the refresh endpoint safe to call repeatedly.

The read endpoint computes on demand when nothing is stored yet, so a teacher
never sees an empty page on a fresh class.

## Aggregates only (AC-05)

The table stores counts and a unit title. It stores no question text and no
student identity — not even a hashed one. The per-turn extraction reuses
`content_gap_service._content_gap_turns`, but only its counts survive into the
table. A test asserts the column set contains neither `question` nor
`student_id`, and that no stored string contains the question text or a student
UUID.

## Configuration

| Key | Default | Meaning |
| --- | --- | --- |
| `CONTENT_GAP_DIGEST_WINDOW_DAYS` | 7 | Digest window length |
| `CONTENT_GAP_DIGEST_INTERVAL_SECONDS` | 3600 | How often the scheduled pass checks |
| `CONTENT_GAP_DIGEST_SCHEDULER_ENABLED` | true | Set false to disable the loop; the endpoints still work |

## Verification

```bash
uv run pytest tests/content_gap -q
uv run pytest tests/migrations/test_syllabus_handover_migration_graph.py -q
uv run ruff check .
```

The migration graph test hardcodes the head revision; it was updated to
`0059_content_gap_digest` with the new `down_revision` chain assertion.
