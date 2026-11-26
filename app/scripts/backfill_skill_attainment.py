"""Re-derive student skill attainments from already-graded quiz attempts.

Attainments are normally written inside the grading transaction. Attempts graded
before the sample-size threshold was lowered hold no rows, and ``grade_attempt``
returns early once ``graded_at`` is set, so they never get a second chance.

Usage:
    python -m app.scripts.backfill_skill_attainment --dry-run
    python -m app.scripts.backfill_skill_attainment
"""

import argparse
import logging
import uuid

from app.config import settings
from app.core.database import get_session_local, init_engine
from app.models.quiz import Quiz, QuizAnswer, QuizAttempt
from app.services.skill_attainment_service import record_attempt_attainments

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("backfill_skill_attainment")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be written without committing.",
    )
    args = parser.parse_args()

    init_engine(settings.database_url)
    db = get_session_local(settings.database_url)()

    try:
        attempts = (
            db.query(QuizAttempt)
            .filter(
                QuizAttempt.status.in_(("SUBMITTED", "EXPIRED")),
                QuizAttempt.graded_at.is_not(None),
            )
            .order_by(QuizAttempt.graded_at)
            .all()
        )
        logger.info("Scanning %d graded attempts.", len(attempts))

        total_changed = 0
        for attempt in attempts:
            quiz = db.query(Quiz).filter(Quiz.id == attempt.quiz_id).one_or_none()
            if quiz is None:
                continue
            answers = {
                answer.question_id: answer
                for answer in db.query(QuizAnswer)
                .filter(QuizAnswer.attempt_id == attempt.id)
                .all()
            }
            changed = record_attempt_attainments(db, quiz, attempt, answers)
            if changed:
                total_changed += changed
                logger.info(
                    "attempt %s (%s): %d skill(s) recorded",
                    attempt.id,
                    quiz.title,
                    changed,
                )

        if args.dry_run:
            db.rollback()
            logger.info("DRY RUN: rolled back %d skill row(s).", total_changed)
        else:
            db.commit()
            logger.info("Committed %d skill row(s).", total_changed)
    finally:
        db.close()


if __name__ == "__main__":
    main()
