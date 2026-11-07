# Course Q&A Agent — Backend

FastAPI backend for **Course Q&A Agent**, a class-scoped study assistant for university courses. Students ask questions against the approved materials of their own class and receive streamed, cited answers; trainers curate the source material; administrators run accounts, classes and platform configuration.

This repository is the backend half of a two-repository project:

- **Frontend:** [208dongpha/course-qa-agent-fe](https://github.com/208dongpha/course-qa-agent-fe)
- **Backend:** [208dongpha/course-qa-agent-be](https://github.com/208dongpha/course-qa-agent-be)

## Product overview

The product is built around class-scoped retrieval rather than a general-purpose chatbot:

- Each class has its own approved documents, syllabus, members and teaching configuration.
- Q&A retrieval is filtered by `class_id`; content from another class must never appear in an answer.
- Answers are generated from numbered course passages and returned with citations, not as unsourced model output.
- A trainer approves uploaded material before it becomes searchable.
- Students can escalate an unsatisfying answer into a ticket handled by the class trainer.
- Trainers can import, review, edit, approve and export quizzes as Excel workbooks.
- Administrators manage users, classes, bulk account imports, email delivery, model keys, retrieval thresholds and system health.

### Roles

Roles are stored in PostgreSQL and enforced by the backend. The frontend hides routes as a UX convenience, but it is not the security boundary.

| Role | Main responsibilities |
|---|---|
| `STUDENT` | Join classes (subject to approval), read class materials/syllabus, ask cited Q&A questions, keep chat history, open and track tickets. |
| `TRAINER` | Own or co-teach classes; manage class materials, syllabus, settings, members, tickets, content gaps and quizzes. |
| `TEACHING_ASSISTANT` | Teacher-facing workspace access where the backend permits it; can review/approve enrollment requests for a class they belong to. Trainer-only management endpoints remain restricted (see [Status and limitations](#status-and-limitations)). |
| `ADMIN` | Platform-wide account, course/class, import, email, model/retrieval configuration and health monitoring. |

There is no self-registration. Accounts are provisioned by an administrator, including through the Excel bulk-import flow.

## Core capabilities

### Class-scoped Q&A

`POST /api/chat` streams Server-Sent Events for one class. The pipeline:

1. Authenticates the caller and verifies access to the requested class.
2. Handles deterministic quick responses and the class-scope gate.
3. Resolves follow-up wording using bounded conversation history.
4. Retrieves class-filtered chunks from Qdrant and optionally reranks them with a Cross Encoder.
5. Routes to curriculum passages, an optional SerpApi Internet source, or a no-evidence response based on configurable thresholds.
6. Streams progress, answer tokens and citations; persists the turn in chat history.

Supporting chat features include daily student quota checks, answer feedback, “ask teacher” ticket creation from an answer, source-file access, PDF highlight/rectangle extraction, and suggested follow-up questions.

### Materials and ingestion

Trainers upload course material for a class. The backend accepts:

- PDF, DOCX, PPTX, XLSX, Markdown and plain text
- up to 100 MB per file

The lifecycle is `pending` → `processing` → `indexed` / `failed` / `rejected`, with replacement versioning. Approval starts background parsing, course-relevance validation, chunking, embedding and Qdrant indexing. Recognized syllabus documents also populate the structured syllabus roadmap. Deleting or replacing a document purges its vectors so stale material cannot answer questions.

### Classes, enrollment and content gaps

- Students can browse a class catalog, request to join, and cancel a pending request.
- Trainers/admins approve or reject enrollment requests.
- Class pages expose overview, syllabus, members and class information.
- Class configuration supports teaching settings, capacity, prerequisites, co-teachers and template copying.
- The content-gap dashboard highlights repeated questions that may need more material.

### Tickets

Tickets are student-initiated only; the system does not auto-create them. A student can escalate a chat answer with explicit confirmation, add details, and track replies. Trainers get a class-scoped inbox, reply, resolve and reopen tickets. Unanswered tickets expire after seven days.

### Quizzes

The quiz subsystem is based on the AI-148 contract:

- `SINGLE_CHOICE`, `MULTIPLE_CHOICE` and `FILL_IN_BLANK` questions
- Import preview/import from the Excel template
- Manual question add/edit/delete and metadata editing
- Draft → published approval with approver audit data
- Approved-only Excel export

Question generation is a seam in the current `main` branch: the review UI can call a regeneration endpoint, but no generator is registered, so the API returns `503` with a clear message. AI-149/AI-150 implementation work is not part of this public snapshot.

### Administration and operations

- User creation, activation/deactivation, password reset and deletion
- Course/class creation, trainer assignment, co-teachers, prerequisites and class status
- Excel account import with per-row results and retry
- Email outbox, SMTP configuration, rate-limited queue processing and retry
- Admin-managed Gemini key pool and model selection
- Retrieval thresholds and a retrieval test endpoint
- System health for PostgreSQL, Qdrant and LLM configuration/connectivity

## Architecture

```mermaid
flowchart LR
    Browser[Next.js frontend] -->|REST + SSE, Bearer JWT| API[FastAPI routers]
    API --> Services[Service layer]
    Services --> PG[(PostgreSQL)]
    Services --> QD[(Qdrant)]
    Services --> Gemini[Google Gemini]
    Services --> SerpApi[SerpApi optional]
    Services --> SMTP[SMTP / email outbox]
```

- **Modular monolith:** `app/routers/` contains HTTP modules; `app/services/` contains business logic; routers call services, and services do not import routers.
- **Layered boundaries:** `app/models/` holds SQLAlchemy models, `app/schemas/` holds Pydantic request/response contracts, and `app/core/` holds shared infrastructure (database, security, dependencies, logging, prompts).
- **Two data stores:** PostgreSQL is the relational source of truth; Qdrant stores vector embeddings and supports class-filtered similarity search. The ingestion service owns the write path across both.
- **Configuration:** every environment-backed setting is centralized in `app/config/config.py` through pydantic-settings; thresholds and connection strings are not hardcoded in routers.
- **Schema/bootstrap:** Alembic owns tracked schema changes. The Docker entrypoint initializes a blank database from current SQLAlchemy metadata and stamps head; a database that already has `alembic_version` is upgraded with `alembic upgrade head`. The revision chain is not a from-scratch installer.
- **Auth:** database-backed login issues an HS256 JWT; bcrypt hashes passwords; role and class authorization are checked in FastAPI dependencies/services.
- **Streaming:** chat responses use SSE with `progress`, `token`, `citation`, `suggestions`, `done` and `error` events.

### Data flow

1. An admin creates users and classes; a trainer is assigned as primary trainer and may have co-trainers.
2. A trainer uploads material to a class and approves it. The ingestion pipeline parses the file, validates relevance, chunks it, embeds it and writes vectors tagged with `class_id` and `document_id`.
3. A student asks a question in the class chat. The backend verifies membership, applies the class-scope gate, resolves the question, retrieves/reranks class material, generates a grounded answer and streams the answer with citations.
4. History and citations are persisted. A student can give feedback or escalate the answer into a ticket.
5. Trainers review tickets, material and quizzes; admins monitor health, email delivery and model/retrieval configuration.

## Tech stack

| Layer | Technology |
|---|---|
| Runtime | Python 3.12 |
| Web API | FastAPI 0.142, Uvicorn |
| Validation/config | Pydantic v2, pydantic-settings |
| Database | PostgreSQL 16, SQLAlchemy 2, psycopg 3 |
| Migrations | Alembic |
| Vector search | Qdrant, langchain-qdrant, qdrant-client |
| LLM / embeddings | Google Gemini via `google-genai`; LangChain text splitters |
| Retrieval | Multilingual Cross Encoder reranker (`RERANKER_MODEL`) |
| Internet source | SerpApi (optional) |
| Documents | pypdfium2, PyMuPDF, python-docx, python-pptx, openpyxl, markitdown |
| Auth | PyJWT (HS256), bcrypt |
| Tooling | uv, pytest, Ruff |
| Packaging | Docker, Docker Compose |

## Repository map

```text
.
├── app/
│   ├── main.py               # FastAPI app, router registration, lifespan seed
│   ├── config/               # Settings and prompt templates
│   ├── core/                 # Database, security, deps, logging, prompts
│   ├── models/               # SQLAlchemy models
│   ├── routers/              # Auth, admin, chat, documents, history, quizzes, student, tickets, ...
│   ├── schemas/              # Pydantic contracts
│   └── services/             # RAG, ingestion, LLM, tickets, quizzes, email, health, ...
├── alembic/                  # Migration environment and revisions
├── tests/                    # pytest suite by feature area
├── docs/                     # API and design documents
│   ├── api-design-health.md
│   └── design/               # Per-story design notes and the core ERD
├── data/templates/           # Quiz Excel template
├── docker-compose.yml        # PostgreSQL + Qdrant + backend + pgAdmin
├── docker-entrypoint.py      # Migrate/initialize DB, then start uvicorn
├── Dockerfile
└── pyproject.toml
```

## Getting started

### Prerequisites

- **Docker** for the supported PostgreSQL + Qdrant + backend setup, including blank-database initialization
- **Python 3.12** (`pyproject.toml` requires `>=3.12,<3.13`) and [uv](https://docs.astral.sh/uv/) for tests, lint and the optional host process
- A **Gemini API key** for document embedding, AI answers, scope decisions and follow-up suggestions
- A **SerpApi key** only if you want Internet-source answers
- SMTP credentials only if you want real credential emails; local mail is dry-run by default

### Docker-first setup (recommended)

The supported blank-database path is the container entrypoint, not a manual Alembic replay.

```bash
cp .env.example .env          # copy and fill in values; never commit real keys
docker compose up -d --build
```

`docker-entrypoint.py` checks for `alembic_version`:

- **Absent** — it creates the current schema from SQLAlchemy metadata and stamps the current head. This is the supported fresh-database initialization.
- **Present** — it runs `alembic upgrade head` to apply tracked revisions.

It then starts uvicorn on port `8000`. Compose also starts PostgreSQL, Qdrant and pgAdmin; the backend and a host uvicorn both use port `8000`, so run one or the other.

Startup seeds the baseline roles, demo accounts and the `CS101-FA26-001` demo class. Add the separate `TEST101-A` sample class/enrollment with:

```bash
docker compose exec backend python -m app.core.seed --dev
```

### Optional host process (already initialized database)

Host uvicorn is only for a PostgreSQL database that already has `alembic_version` — initialized once by the Docker-first path above, or prepared by your team. It is **not** a blank-database bootstrap. Stop the backend container first if it is running:

```bash
docker compose stop backend
uv sync
# DATABASE_URL in .env points at the initialized database
uv run alembic upgrade head   # apply pending tracked revisions
uv run uvicorn app.main:app --reload --port 8000
```

If PostgreSQL/Qdrant run in Compose, start only those services after the database is initialized:

```bash
docker compose up -d postgres qdrant
```

Do not start the backend container on port `8000` at the same time as host uvicorn.

### Health check

```bash
curl http://localhost:8000/health
```

`/health` is public and always returns HTTP `200`; the body reports `status` (`ok` or `degraded`) and component status for PostgreSQL, Qdrant and LLM configuration. It does not make a live Gemini call on the Docker healthcheck path. The admin monitoring endpoint performs a live LLM probe.

### Local demo accounts

The seed data in `app/core/seed.py` is for local development only:

| Role | Email | Local password |
|---|---|---|
| Admin | `admin@academic.edu.vn` | `Admin@123` |
| Trainer | `teacher@academic.edu.vn` | `Teacher@123` |
| Student | `student@academic.edu.vn` | `Student@123` |

Change or remove these accounts in any shared environment. The `BOOTSTRAP_ADMIN_EMAIL` / `BOOTSTRAP_ADMIN_PASSWORD` settings control the bootstrap admin created by the login path when a fresh database has no admin yet.

### Database migrations

- Alembic revisions live in `alembic/versions/`; `alembic/env.py` reads the database URL from application settings.
- `0001_initial_schema` creates tables from the current SQLAlchemy metadata, and the later revisions target databases that already exist. The revision chain is **not** a from-scratch installer; do not start a blank database with `alembic upgrade head`.
- **Blank database:** use the Docker entrypoint path (`create_all` from current metadata, then `stamp head`) and let it start the API.
- **Tracked database** (has `alembic_version`): the entrypoint runs `alembic upgrade head`; a host process may run `uv run alembic upgrade head` before uvicorn.
- **Untracked non-empty database:** the entrypoint checks only whether `alembic_version` exists, not whether the database is empty or matches the models. It would create missing tables and stamp the current head, which can hide schema drift or missing columns. This is not a general legacy-database repair; back up, inspect the schema, and plan the migration deliberately.
- Do **not** run `alembic stamp head` against an arbitrary existing database, and do not delete database volumes as a routine upgrade step. Back up or repair deliberately.

### Configuration

Copy `.env.example` to `.env`. The full list, comments and defaults live in that file. The main groups are:

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string |
| `QDRANT_URL` | Qdrant REST endpoint |
| `APP_ENV` | `local`, `development` or `production`; production disables interactive API docs |
| `CORS_ORIGINS` | JSON array of allowed frontend origins |
| `JWT_SECRET` / `JWT_EXPIRE_MINUTES` | JWT signing key and token lifetime |
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | Gemini credentials; `GOOGLE_API_KEY` is accepted as an alias |
| `GEMINI_KEY_ENCRYPTION_KEY` | Encrypts admin-managed Gemini keys at rest; production should set a dedicated value |
| `SERPAPI_API_KEY` | Optional Internet-source search |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_SENDER_EMAIL` / `SMTP_APP_PASSWORD` | Email sender configuration |
| `EMAIL_DRY_RUN` | `true` records mail without sending SMTP |
| `DOCUMENT_STORAGE_DIR` | Persistent directory for uploaded source files |
| `BOOTSTRAP_ADMIN_EMAIL` / `BOOTSTRAP_ADMIN_PASSWORD` | First admin on a fresh database |
| `DECISION_*` / `CHAT_*` / `RERANKER_MODEL` | Class-scope, follow-up and retrieval tuning |

Secrets belong in the environment, never in the repository. The admin APIs return whether a secret is configured, not the secret value.

### API documentation

With `APP_ENV=local` (or any value other than `production`), FastAPI exposes:

- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`
- OpenAPI JSON: `http://localhost:8000/openapi.json`

Production disables all three.

### Tests and lint

```bash
uv run pytest -q
uv run ruff check .
```

The test suite is organized by feature under `tests/`. This README does not claim a current pass count; run the commands against the revision you are using.

### CI

`.gitlab-ci.yml` defines two jobs on merge requests and `main`:

- `ruff check .`
- `pytest -q`

There is no CD/image-push job in this repository. `buildspec.yml` is a separate CodeBuild buildspec that builds and pushes a Docker image to ECR when used by the deployment environment.

### Deployment

The `Dockerfile` builds a Python 3.12 runtime image and the entrypoint migrates the database before starting uvicorn. `buildspec.yml` describes an ECR image build. Runtime configuration (database URL, JWT secret, SMTP credentials, API keys, CORS origins) belongs in the deployment environment, not in Git. This README does not assert that a live environment is currently deployed; validate the target environment separately.

## Documentation

- [Core ERD](docs/design/ai-119-core-data-model.md)
- [RAG Q&A backend](docs/design/ai-61-rag-qa-backend.md)
- [Contextual follow-up](docs/design/ai-63-contextual-follow-up.md)
- [Document upload](docs/design/ai-35-upload-documents.md)
- [Document chunking](docs/design/ai-51-document-chunking.md)
- [Embedding and Qdrant](docs/design/ai-53-embedding-qdrant.md)
- [Processing, approval and retry](docs/design/ai-55-processing-status-approval-retry.md)
- [Quiz schema and Excel contract](docs/design/ai-148-quiz-schema-excel-contract.md)
- [Quiz review/approve/export](docs/design/ai-151-quiz-review-approve-export.md)
- [Quiz Excel import](docs/design/ai-152-quiz-excel-import.md)
- [Admin onboarding](docs/design/ai-31-admin-onboarding.md)
- [Health check API](docs/api-design-health.md)

The design notes are useful history, but code and migrations in this repository are the source of truth when they disagree.

## Status and limitations

This README describes the tracked code on the `main` branch, not feature branches or uncommitted work.

- **Question generation is not enabled:** the quiz review UI includes a regeneration action, but `main` ships only the generator seam; the endpoint returns `503` until a generator is registered. AI-149/AI-150 generation, validation and confidence metadata are not part of this snapshot.
- **Student quiz delivery and grading are not exposed here:** quiz schema/grading services and models exist, but this repository does not expose student attempt APIs or a student quiz-taking UI.
- **Attendance is data-model work only:** attendance/holiday models and migrations exist, without an attendance API or UI.
- **Teaching assistants are not trainers:** the frontend may show the teacher portal to a TA, but trainer-only backend guards still apply. Materials, quizzes and class settings currently require `TRAINER` or `ADMIN`; the ticket inbox is `TRAINER`-only. TAs can use class/chat surfaces where membership allows and can approve enrollment requests for their class.
- **AI and Internet features need credentials:** Gemini-backed ingestion/chat features are unavailable or degraded without a Gemini key; Internet answers require `SERPAPI_API_KEY`. Health reports configuration readiness rather than calling the model on the public liveness path.
- **No live deployment or test-green claim:** CI configuration and a Docker build exist, but this README does not verify a deployed environment or a current all-green test run.
- **Some design notes are historical:** several files under `docs/design/` record the state at the time of their story. Treat the code and migrations as authoritative.
