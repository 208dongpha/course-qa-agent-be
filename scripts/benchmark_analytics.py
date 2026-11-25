"""Benchmark the teacher analytics aggregate for one class (AI-214, Phase 6).

Seeds one throwaway class with ``--sessions`` chat sessions × ``--turns`` turns
(two messages per turn: USER + ASSISTANT), then times ``build_class_analytics()``
for the 30- and 90-day windows.

The result decides whether ``chat_message`` needs a new index (design doc §11):
p95 under 200 ms means no migration.

Run from the backend root; ``DATABASE_URL`` is read from ``.env``:

    python scripts/benchmark_analytics.py
    python scripts/benchmark_analytics.py --sessions 200 --turns 25

Seeded rows are deleted afterwards unless ``--keep`` is passed.
"""

from __future__ import annotations

import argparse
import math
import statistics
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.database import get_session_local
from app.models.chat import ChatMessage, ChatSession
from app.models.course import Class, Enrollment
from app.models.user import Role, User
from app.services import analytics_service

BENCH_EMAIL_DOMAIN = "example.invalid"

QUESTION_TEMPLATES = (
    "how do pointers work in this example",
    "explain recursion with a small case",
    "which sorting algorithm is fastest here",
    "how do graphs represent edges",
    "why are hash tables fast",
    "how do trees balance themselves",
    "when should i use dynamic programming",
    "what is the complexity of this loop",
    "what is the weather today",
    "tell me something unrelated",
)


def _seed(
    db: Session, sessions: int, turns: int
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Create an isolated trainer + class with the requested volume."""
    suffix = uuid.uuid4().hex[:8]
    trainer_role = db.scalar(select(Role).where(Role.name == "TRAINER"))
    student_role = db.scalar(select(Role).where(Role.name == "STUDENT"))
    if trainer_role is None or student_role is None:
        raise SystemExit("Roles are missing — seed the database first.")

    trainer = User(
        full_name="AI-214 Benchmark Trainer",
        email=f"ai214-bench-trainer-{suffix}@{BENCH_EMAIL_DOMAIN}",
        role_id=trainer_role.id,
    )
    student = User(
        full_name="AI-214 Benchmark Student",
        email=f"ai214-bench-student-{suffix}@{BENCH_EMAIL_DOMAIN}",
        role_id=student_role.id,
    )
    db.add_all([trainer, student])
    db.flush()

    clazz = Class(
        trainer_id=trainer.id,
        code=f"AI214-{suffix}",
        name="AI-214 Benchmark",
        semester="1",
        academic_year="2026-2027",
    )
    db.add(clazz)
    db.flush()

    db.add(Enrollment(class_id=clazz.id, student_id=student.id, status="ACTIVE"))

    # Spread every turn across the last 90 days so both windows see data.
    now = datetime.now(UTC)
    total_turns = sessions * turns
    session_ids = [uuid.uuid4() for _ in range(sessions)]
    db.execute(
        insert(ChatSession),
        [
            {
                "id": session_id,
                "user_id": student.id,
                "class_id": clazz.id,
                "title": f"Bench session {index}",
                "created_at": now - timedelta(days=90),
                "updated_at": now,
                "is_pinned": False,
                "pinned_at": None,
            }
            for index, session_id in enumerate(session_ids)
        ],
    )

    message_rows: list[dict[str, object]] = []
    for turn_index in range(total_turns):
        session_id = session_ids[turn_index % sessions]
        when = now - timedelta(minutes=(total_turns - turn_index) * 20)
        user_id = uuid.uuid4()
        message_rows.append(
            {
                "id": user_id,
                "session_id": session_id,
                "role": "USER",
                "content": QUESTION_TEMPLATES[turn_index % len(QUESTION_TEMPLATES)],
                "feedback": None,
                "parent_message_id": None,
                "used_web_search": False,
                "excluded_from_context": False,
                "created_at": when,
            }
        )
        message_rows.append(
            {
                "id": uuid.uuid4(),
                "session_id": session_id,
                "role": "ASSISTANT",
                "content": "benchmark answer",
                "feedback": ("helpful", "not_helpful", None)[turn_index % 3],
                "parent_message_id": user_id,
                "used_web_search": turn_index % 4 == 0,
                "excluded_from_context": False,
                "created_at": when,
            }
        )

    db.execute(insert(ChatMessage), message_rows)
    db.commit()
    return trainer.id, student.id, clazz.id


def _cleanup(
    db: Session, trainer_id: uuid.UUID, student_id: uuid.UUID, class_id: uuid.UUID
) -> None:
    # chat_message cascades from chat_session.
    db.execute(delete(ChatSession).where(ChatSession.class_id == class_id))
    db.execute(delete(Enrollment).where(Enrollment.class_id == class_id))
    db.execute(delete(Class).where(Class.id == class_id))
    db.execute(delete(User).where(User.id.in_([trainer_id, student_id])))
    db.commit()


def _time(call: Callable[[], object], runs: int, warmup: int) -> list[float]:
    for _ in range(warmup):
        call()
    samples: list[float] = []
    for _ in range(runs):
        started = time.perf_counter()
        call()
        samples.append((time.perf_counter() - started) * 1000)
    return samples


def _p95(samples: list[float]) -> float:
    ordered = sorted(samples)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", type=int, default=200, help="Chat sessions to seed")
    parser.add_argument("--turns", type=int, default=25, help="Turns per session")
    parser.add_argument("--runs", type=int, default=20, help="Timed repetitions")
    parser.add_argument("--warmup", type=int, default=3, help="Untimed warm-up runs")
    parser.add_argument("--keep", action="store_true", help="Keep the seeded rows")
    args = parser.parse_args()

    if args.sessions < 1 or args.turns < 1:
        raise SystemExit("--sessions and --turns must be positive.")

    session_factory = get_session_local(settings.database_url)
    db: Session = session_factory()
    seeded: tuple[uuid.UUID, uuid.UUID, uuid.UUID] | None = None
    try:
        print(
            f"backend={db.bind.dialect.name} sessions={args.sessions} turns={args.turns} "
            f"messages={args.sessions * args.turns * 2} "
            f"runs={args.runs} warmup={args.warmup}"
        )
        seeded = _seed(db, args.sessions, args.turns)
        class_id = seeded[2]
        clazz = db.get(Class, class_id)
        assert clazz is not None

        print()
        print(f"{'days':>4} | messages | median_ms |  p95_ms")
        print(f"{'-' * 4}-+----------+-----------+--------")
        for days in (30, 90):

            def call(days: int = days) -> int:
                payload = analytics_service.build_class_analytics(db, clazz, days)
                return payload.totals.questions

            questions = call()
            samples = _time(call, args.runs, args.warmup)
            print(
                f"{days:>4} | {questions:>8} | {statistics.median(samples):>9.2f} | "
                f"{_p95(samples):>7.2f}"
            )
    finally:
        if seeded is not None:
            if args.keep:
                print(f"\nkept rows: class={seeded[2]}")
            else:
                _cleanup(db, *seeded)
        db.close()


if __name__ == "__main__":
    main()
