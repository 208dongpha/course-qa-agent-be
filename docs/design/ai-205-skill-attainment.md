# AI-205 - Student skill attainment and profile API

## Scope

AI-205 persists the highest skill level a student actually attained during quiz
grading and exposes three read-only views: the student's own achievements,
their class skills, and the teacher attainment matrix. Writing attainment stays
inside the grading transaction; no PASS/PASS-only rule is added.

## Persisted attainment

`student_skill_attainment` (migration `0057_student_skill_attainment`) has one
row per `(student_id, skill_id)`:

- `level` - highest canonical attained level; only increases.
- `attempt_id`, `class_id`, `attained_at` - evidence attempt/class/time.
- `created_at`/`updated_at`.

Only a graded skill with an achieved level other than `NONE` is written.
`NO_EXPERIENCE` is a valid attained level; no-data, insufficient sample
(provisional with no passed level), and below-threshold results do not create a
row. Grading a FAIL quiz can still attain an individual skill. The migration is
additive and does not backfill historical attempts; lazy grading records an
attempt when it later runs.

`app/services/skill_evaluation.py` is the single evaluator shared by the quiz
radar and attainment writer. It uses the real question `skill_id`, rubric
`threshold_pct` values, canonical alias normalization, and existing
gating/ceiling behavior. A lower or equal later attempt cannot downgrade the
level or replace the evidence attempt. The grading hook keeps
`commit=False` semantics and is idempotent; concurrent upserts use row locking
and a savepoint where the database supports it.

## Read APIs

All endpoints require authentication and return only the caller's authorized
scope. Identity is taken from the token; no `student_id` query parameter exists.

- `GET /api/skills/me/achievements` - STUDENT only. Returns attained skills with
  canonical `level`, `attained_at`, and optional evidence:
  `class_id/code/name`, `quiz_title`, and `score/max_score/percentage` from the
  stored attempt that earned the current highest level. Unavailable evidence is
  returned as null fields, never recomputed or faked. Skills that were not
  attained are omitted.
- `GET /api/skills/me/classes` - STUDENT only. Returns every active enrolled
  class and its assigned skills with:
  - `NOT_ASSESSED` - no graded attempt has included the skill;
  - `NOT_ATTAINED` - a graded attempt included it but no level was attained;
  - `ATTAINED` - the persisted highest level.
  `assessed = status != NOT_ASSESSED`; `level`/`attained_at` are null when not
  attained. GET does not grade, recompute, or write.
- `GET /api/skills/classes/{class_id}/matrix` - ADMIN, primary trainer, or
  co-trainer of that class only. Paginated students/skills for the class. Cells
  contain only `skill_id`, `status`, `level` (global highest level); no attempt,
  evidence, score, source class, or timestamp is exposed.

## Non-goals

- No quiz creation, generation, blueprint, import, or Question Bank changes.
- No skill/group taxonomy or rubric CRUD changes; thresholds and grading policy
  are used as-is.
- No retake/attempt-limit changes and no backfill of historical attempts.
- No client-supplied student identity and no cross-class teacher access.
