# AI-209 — Show the Skills a Course Delivers on the Syllabus Page

> **Ticket:** AI-209 · **Status:** Design (backend)
> **Branch:** `features/Design_SkillsOnSyllabus` · **Companion UI design:**
> `course-qa-agent-fe/docs/design/ai-209-skills-on-syllabus.md`
> **Epic:** AI-147 — Quiz Generation & Assessment

## Purpose

A student's syllabus page currently answers two questions: *what chapters does this
course cover* (`SyllabusRoadmap`) and *which materials are approved* (`Materials`). It
does not answer the question the student actually cares about:

> *"What will I be able to do when I finish this course?"*

This task adds a third block — **"Skills you will gain"** — at the end of the syllabus
page. It reads the skills the trainer has assigned to the class and shows each one's
name, group and a short description.

The block is **read-only**. No new table, no new endpoint, no new column. The only
backend change is exposing one field that already exists in the database but is
currently dropped before it reaches the student.

## Scope and confirmed team decisions

- **Reuse the existing endpoint (AC-01, AC-04):** `GET /api/skills/me/classes` already
  returns every class the caller is enrolled in, with its assigned skills. Shipped by
  AI-205 (`fdeb38a`). This task does not add or change any endpoint.
- **Expose `description` (AC-02):** `Skill.description` exists in the model and is
  already returned to trainers and admins via `SkillRead`. It is missing only from
  `StudentClassSkillRead`, which is a standalone `BaseModel` that does not inherit
  `SkillBase`. Adding it is a one-field change.
- **No migration:** every value the block displays already exists in the database. See
  *Why no migration* below.
- **AC-03 is out of scope:** linking a skill to a syllabus unit requires a
  teacher-facing input that does not exist. See *Why AC-03 is out of scope*.
- **AC-07 is out of scope:** no screenshot attachment, by decision of the implementer
  (2026-11-25).
- **Filtering happens on the client:** the endpoint returns every enrolled class, so the
  UI selects the one matching the page's `class_id`. The endpoint is deliberately left
  untouched to avoid conflicting with AI-205.

## Data sources

Every value the block renders maps to a column that already exists:

| Displayed value | Source | Table |
|---|---|---|
| Skill name | `skill.name` | `skill` |
| Skill group | `skill_group.name` via `skill.group` | `skill_group` |
| Short description | `skill.description` | `skill` |
| Which skills belong to the class | `class_skill.skill_id` | `class_skill` |
| Which classes the student takes | `enrollment` where `status = 'ACTIVE'` | `enrollment` |
| Skill count badge | `len(skills)` | — |

`class_skill_rows()` in `app/services/skill_profile_service.py` loads the full `Skill`
row with `select(Skill)` and eager-loads `Skill.group`. `skill.description` is therefore
already in memory when the DTO is built — **no extra query, no N+1**.

## Why no migration

| Data needed | Already available | New column? |
|---|---|---|
| Skill name | `skill.name` | No |
| Skill group | `skill_group.name` | No |
| Skill description | `skill.description` (`nullable=True`) | No |
| Class ↔ skill link | `class_skill` (AI-159) | No |
| Student ↔ class link | `enrollment` | No |
| Attainment level | `student_skill_attainment` (AI-205) | No |

No Alembic revision is created. The current head is
`0057_student_skill_attainment` and this task does not move it.

## Why AC-03 is out of scope

AC-03 asks: *"When a skill is tied to a syllabus Unit, that Unit is shown alongside it."*

**The link does not exist in the schema.**

```python
class ClassSkill(Base):
    __tablename__ = "class_skill"
    id:         UUID
    class_id:   UUID FK class.id
    skill_id:   UUID FK skill.id
    created_at: TIMESTAMPTZ
    # no unit_number, no unit_id
```

There is no join table between `skill` and `syllabus_unit` either. The two sources are
produced independently:

| Source | Produced by | Stored in |
|---|---|---|
| Unit (chapter / session) | Parsed automatically from an uploaded syllabus file | `syllabus_unit` |
| Skill | Admin creates it in the school catalogue; trainer ticks it to assign to a class | `skill` & `class_skill` |

### Measured evidence that no automatic mapping is possible

The repository already contains a keyword-matching helper,
`question_bank_service._match_unit_for_skill()`. It was run against the three real skills
of class `8f4d1566-c01a-4566-b7d1-8c323ea743ca`:

```
CPP_OOP_PILLARS   -> Unit 2: Data Structures and OOP Basics    correct
CPP_CMAKE         -> Unit 1: C++ Programming Fundamentals      arguable
SYS_LINUX_CLI     -> Unit 1: C++ Programming Fundamentals      WRONG
```

`SYS_LINUX_CLI` is *"Linux Shell & System Calls"* — bash, `fork`, `execve`, `strace`. The
syllabus of that class teaches C++ and **mentions Linux nowhere**:

```
Unit 1: no match    Unit 3: no match
Unit 2: no match    Unit 4: no match
```

(Checked against both `unit_title` and `content` of all four units.) The helper falls
through to `return syllabus_units[0]` and assigns the skill to Unit 1 by default.

Rendering that would tell the student *"Linux Shell & System Calls — Unit 01: C++
Programming Fundamentals"*, which is false.

### Conclusion

A correct AC-03 needs a human to record the link — a unit selector in the assign-skills
dialog, plus a migration, plus a PATCH endpoint, plus the display. That is a separate
task. **AC-03 is out of scope here.**

## Why `_match_unit_for_skill()` must not be reused

That helper exists to pick *a* unit when generating quiz questions, where a plausible
guess is acceptable and the result is never shown to a student as fact. Displaying a
guessed unit on the syllabus page is a different contract: the student reads it as
truth. It must not be reused for display.

## API design

**No endpoint is added or modified.** The response of an existing endpoint gains one
field.

| Method and path | Auth | Purpose |
|---|---|---|
| `GET /api/skills/me/classes` | Student only (`_require_student`) | Every class the caller is enrolled in, with its assigned skills |

### Response payload contract

`GET /api/skills/me/classes`

```json
{
  "classes": [
    {
      "class_id": "8f4d1566-c01a-4566-b7d1-8c323ea743ca",
      "class_code": "C-205",
      "class_name": "Class Charlie",
      "semester": "Fall",
      "academic_year": "2026",
      "skills": [
        {
          "skill_id": "a1b2c3d4-0000-0000-0000-000000000001",
          "code": "CPP_CMAKE",
          "name": "CMake (C++ Build Tool)",
          "group_name": "C/C++ & Low-Level Systems Programming",
          "description": "CMake is an open-source, cross-platform family of tools designed to build, test, and package C++ software. This competency evaluates writing CMakeLists.txt files, defining executable and library targets, managing target_link_libraries, handling compiler flags and standards (C++17/20), and configuring external dependencies via FetchContent.",
          "assessed": false,
          "status": "NOT_ASSESSED",
          "level": null,
          "attained_at": null
        }
      ]
    }
  ]
}
```

The only difference from the current payload is the `description` key.

### Field contract

| Field | Type | Notes |
|---|---|---|
| `description` | `string \| null` | `null` when the admin created the skill without a description. Clients must render the skill without a description paragraph rather than breaking. |

## Errors

Unchanged from AI-205:

| Status | When |
|---|---|
| `401` | Missing or invalid Bearer token. |
| `403` | Caller is not a `STUDENT` (`Only a student can read their own skill profile.`). |

There is no `404`: the endpoint is not class-scoped. A student with no enrolment gets
`200` with `classes: []`.

## Why the endpoint returns every class

`list_student_class_skills()` iterates all classes the student is actively enrolled in
and returns one entry per class. This is intentional for the profile page, which shows
the student's skills across their whole semester.

For the syllabus page the UI needs one class only, so the client selects:

```ts
const mine = payload.classes.find((c) => c.class_id === classId);
```

**The endpoint is not narrowed to a single class in this task.** Changing its shape would
touch AI-205's contract and risk conflicting with its owner. Filtering on the client is
one line and has no downside at this scale (a student takes a handful of classes).

## Sequence

```mermaid
sequenceDiagram
    participant S as Student (browser)
    participant FE as Syllabus page
    participant API as GET /api/skills/me/classes
    participant SVC as skill_profile_service
    participant DB as PostgreSQL

    S->>FE: open /student/class/{id}/syllabus
    FE->>API: GET (Bearer token)
    API->>API: _require_student(user) → 403 if not STUDENT
    API->>SVC: list_student_class_skills(db, user.id)
    SVC->>DB: Class JOIN Enrollment (status='ACTIVE', class != ARCHIVED)
    SVC->>DB: class_skill_rows(class_ids) — one query, full Skill rows
    SVC->>DB: _attainments_by_skill(student, skill_ids)
    SVC->>DB: _assessed_skill_pairs(student, skill_ids)
    DB-->>SVC: rows
    SVC-->>API: [StudentClassSkillsRead]
    API-->>FE: { classes: [...] }
    FE->>FE: classes.find(c => c.class_id === classId)
    FE-->>S: render block (or empty notice)
```

## Access control

| Role | Result |
|---|---|
| Student (enrolled) | `200`, sees their own classes only |
| Student (not enrolled in the class) | `200`, that class is absent from `classes` |
| Trainer / Teaching assistant | `403` — `_require_student` rejects |
| Admin | `403` — `_require_student` rejects |

Identity always comes from the token. There is no `student_id` query parameter, so a
student cannot read another student's profile.

## Backward compatibility

- `description` is **added**, optional, and defaults to `null`. No existing key is
  renamed or removed.
- Clients that ignore unknown keys are unaffected.
- The frontend type `StudentClassSkill` gains one field; existing mocks in
  `lib/skill-profile-api.test.ts` may need `description: null` added to satisfy
  TypeScript, which is a type-completeness fix, not a behaviour change.

## Backend responsibilities

| File | Change |
|---|---|
| `app/schemas/skill.py` | `StudentClassSkillRead` gains `description: str \| None = None` |
| `app/services/skill_profile_service.py` | `StudentClassSkillRead(...)` passes `description=skill.description` |
| `tests/quizzes/test_skill_profile_api.py` | `_skill()` helper gains a `description` parameter; two new tests |

No router change. No `app/main.py` change. No Alembic file.

## Edge cases

- **Skill with no description:** `skill.description` is `nullable=True`. The DTO carries
  `null`; the UI renders the card without a description paragraph.
- **Class with no assigned skill:** `list_student_class_skills()` already returns the
  class with `skills: []` — documented in its docstring as the way the UI distinguishes
  "not assessed yet" from "no skills configured".
- **Student not enrolled in the class:** the class is absent from `classes`; the UI shows
  the same light notice as an empty class.
- **Skill assigned via the legacy `skill.class_id` binding:** `class_skill_rows()` merges
  both sources and de-duplicates by skill id, so older classes keep their taxonomy.
- **Archived class:** filtered out by `Class.status != "ARCHIVED"`.

## Test coverage

Two new tests in `tests/quizzes/test_skill_profile_api.py`, reusing the existing
`db_session` / `client` / `seed` / `_headers` fixtures:

| Test | Asserts |
|---|---|
| `test_student_class_skills_expose_the_skill_description` | A skill created with a description returns it verbatim in `/api/skills/me/classes` |
| `test_student_class_skills_description_is_null_when_skill_has_none` | A skill created without a description returns `null` and the payload still validates |

The fixture helper `_skill()` is extended with a `description` parameter rather than
setting the attribute at each call site.

Existing AI-205 tests must stay green, in particular
`test_student_class_skills_include_not_assessed_skills` and
`test_student_only_sees_classes_they_are_enrolled_in`.

Run:

```bash
.\.venv-win\Scripts\python.exe -m pytest tests/quizzes/test_skill_profile_api.py -v
.\.venv-win\Scripts\python.exe -m ruff check .
```

## Acceptance Criteria Mapping

| Jira AC | Implementation | Status |
|---|---|:---:|
| **AC-01** | Syllabus page has a "Skills you will gain" block | Out of this doc (UI) — see companion UI design |
| **AC-02** | Each skill shows name, group and a short description | **This doc** — `description` added to `StudentClassSkillRead` |
| **AC-03** | Unit shown alongside a skill | **Out of scope** — no `skill ↔ unit` link exists; see *Why AC-03 is out of scope* |
| **AC-04** | Students see the block on their own syllabus page | Out of this doc (UI) — endpoint already scoped to the caller's token |
| **AC-05** | A class with no skills shows a light notice | Out of this doc (UI) — service already returns `skills: []` |
| **AC-06** | Existing syllabus sections unchanged | Out of this doc (UI) |
| **AC-07** | Screenshot attached | **Out of scope** — by decision of the implementer |
| **AC-08** | `npm run build` and `npm test` stay green | Out of this doc (UI) |
