"""Backfill BM25 sparse vectors on the configured Qdrant collection without calling Gemini.

Usage:
    uv run python -m app.scripts.backfill_bm25
"""

from __future__ import annotations

import logging

from app.config import settings
from app.services.vector_store.qdrant_store import ensure_default_hybrid_collection

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)


def main() -> int:
    updated = ensure_default_hybrid_collection()
    logger.info(
        "Qdrant collection '%s' is hybrid BM25 ready (%d point(s) migrated/backfilled).",
        settings.collection_name,
        updated,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
