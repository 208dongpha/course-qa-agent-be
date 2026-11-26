# AI-141 — Word bounds on a student question

> **Ticket:** AI-141 · **Status:** Implemented
> **Branches:** `features/Implementation_QuestionWordLimit` (BE and FE)
> **Related stories:** AI-61 (class-scoped chat), AI-183 (unified error envelope).

## Purpose

A one-word question ("why?") gives the assistant nothing to retrieve against,
and a whole assignment pasted into the box cannot be answered at all. Both ends
waste a model call and a student's daily quota. This story bounds the question
by **words** on both ends, and shows the student why the send button is off
before they press it.

## Counting by words, not characters (AC-05)

A Vietnamese question packs the same meaning into fewer characters than an
English one. A character limit would therefore reject Vietnamese students far
earlier than English ones — the exact opposite of treating them the same.

Both sides count the same way: trim, then split on any run of whitespace and
drop empty tokens. That is `str.split()` in Python and `/\s+/` in TypeScript.

| Question | Words |
| --- | --- |
| `Why?` | 1 |
| `Mạng nơ-ron là gì?` | 4 |
| `What is a neural network?` | 5 |

The rule lives in two mirrored modules, `app/core/word_limit.py` and
`features/chat/word-limit.ts`. They must be kept in step; each file's docstring
says so.

## Configurable bounds (AC-04)

| Key | Default | Range |
| --- | --- | --- |
| `QUESTION_MIN_WORDS` | 3 | 1–100 |
| `QUESTION_MAX_WORDS` | 200 | 10–2000 |

Both are `Field(...)` settings, so they change from the environment without a
rebuild.

The composer does **not** hardcode the numbers. `GET /api/chat/quota` already
runs on every chat mount to fetch the daily allowance, so the two bounds ride
along on that response:

```json
{ "limit": 20, "used": 3, "remaining": 17, "resets_at": "...",
  "min_words": 3, "max_words": 200 }
```

That keeps the hint and the 422 in agreement by construction: one source of
truth, one round trip. The frontend falls back to the same defaults when the
field is absent, so an older backend does not break the composer.

## The three enforcement points

| Where | Behaviour | AC |
| --- | --- | --- |
| Below minimum | Send disabled; hint says how many words are still missing | AC-01 |
| Above maximum | Send disabled; hint says how many words over | AC-02 |
| `POST /api/chat` | 422 with a readable message | AC-03 |

The keyboard path matters: `Enter` calls the same `handleSend`, so the bound is
checked there too rather than only on the disabled button.

The 422 comes from `ChatRequest.normalize_message`, which already trimmed the
message. It now also calls `validate_word_count`, so the check runs during
request validation — before class access, before the quota is spent, and before
any model call. AI-183's envelope turns the `ValueError` into:

```json
{ "detail": [ { "msg": "Value error, Question is too short: 1 of at least 3 words. Add 2 more words." } ],
  "error": { "code": "VALIDATION_ERROR", "message": "message: Value error, Question is too short: ..." } }
```

The legacy `detail` array is untouched, so the existing frontend keeps working.

## What is deliberately not bounded

Only the chat question is bounded. `TicketCreate.question` (the "ask my
teacher" flow) and `ChatMessageBase.content` (history append) are left alone:
a ticket is a deliberate escalation that may legitimately be longer, and the
history endpoint persists messages the client already sent. Widening the bound
to those is a separate decision, not a silent side effect of this story.

## Verification

```bash
# Backend
uv run pytest tests/core/test_word_limit.py tests/chat/test_schema.py -q
uv run pytest tests/chat/test_router.py -q -k "word or minimum or maximum or quota"
uv run ruff check .

# Frontend
npx vitest run features/chat/chat-input.word-limit.test.tsx
npx eslint features/chat/chat-input.tsx features/chat/word-limit.ts
```

Tests cover below-minimum, the exact boundary on both ends, above-maximum, and a
valid question (AC-06), plus the Vietnamese/English parity case (AC-05).
