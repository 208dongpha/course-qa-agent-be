"""AI-168: judge whether web results actually answer the question.

The Cross Encoder scores lexical overlap, so it cannot tell a C++ pointer from
a mouse cursor, and it rates a page about a dog breed as perfectly relevant to
"pointer là gì". One LLM call judges every candidate by meaning instead, which
is the only signal that separates those cases.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence

from sqlalchemy.orm import Session

from app.config import settings
from app.core.prompt_manager import get_prompt_manager
from app.services import rag_service

logger = logging.getLogger(__name__)

JUDGE_PROMPT = "web-relevance-judge-prompt"
# Enough of each page for the judge to recognise the topic; the full body would
# waste tokens without changing the verdict.
JUDGE_SNIPPET_CHARS = 600

JudgeFn = Callable[[str, Sequence[rag_service.WebResult]], Awaitable[Sequence[str]]]


def _build_candidates(results: Sequence[rag_service.WebResult]) -> str:
    """Render the candidate pages as an id-labelled block for the judge."""

    blocks: list[str] = []
    for index, result in enumerate(results, start=1):
        snippet = " ".join((result.content or "").split())[:JUDGE_SNIPPET_CHARS]
        blocks.append(f"S{index}\nTitle: {result.title}\nExcerpt: {snippet}")
    return "\n\n".join(blocks)


def _parse_relevant_ids(raw: str, count: int) -> list[str] | None:
    """Return the ids the judge kept, or ``None`` when the reply is unusable."""

    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip(), flags=re.IGNORECASE)
    try:
        payload = json.loads(cleaned)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    ids = payload.get("relevant")
    if not isinstance(ids, list):
        return None
    valid = {f"S{index}" for index in range(1, count + 1)}
    return [str(item) for item in ids if str(item) in valid]


async def _ask_judge(
    db: Session | None, question: str, results: Sequence[rag_service.WebResult]
) -> Sequence[str]:
    """Call the judge model once and return the ids it kept."""

    from langchain_core.messages import HumanMessage, SystemMessage

    from app.services.llm import gateway

    prompt = get_prompt_manager().format(
        JUDGE_PROMPT,
        question=question,
        candidates=_build_candidates(results),
    )
    raw = await gateway.ainvoke_chat(
        db,
        [
            SystemMessage(content=str(prompt["system-prompt"])),
            HumanMessage(content=str(prompt["user-prompt"])),
        ],
        model=settings.web_relevance_judge_model,
        timeout=settings.web_relevance_judge_timeout_seconds,
        allow_fallback=False,
    )
    parsed = _parse_relevant_ids(raw, len(results))
    if parsed is None:
        raise ValueError("Web relevance judge returned an unusable reply.")
    return parsed


async def judge_web_results(
    question: str,
    results: Sequence[rag_service.WebResult],
    *,
    db: Session | None = None,
    judge_fn: JudgeFn | None = None,
) -> list[rag_service.WebResult]:
    """Keep only the pages the judge says answer the question (AI-168).

    Fails open: a disabled judge, a provider error, a timeout or an unparseable
    reply all keep every result, because losing the only usable source is worse
    than showing an extra one. Only the counts are logged — never the question,
    a title, a URL or page text.
    """

    if not results:
        return []
    if not settings.web_relevance_judge_enabled:
        # WEB_RELEVANCE_JUDGE_ENABLED=false falls back to the cheaper Cross
        # Encoder filter, which is weaker but costs no LLM call.
        return await asyncio.to_thread(rag_service.filter_relevant_web_results, question, results)

    ask = judge_fn or (lambda q, r: _ask_judge(db, q, r))
    try:
        kept_ids = set(await ask(question, results))
    except Exception:  # noqa: BLE001 - a judge failure must not lose the results
        logger.warning("Web relevance judge failed; keeping all %d results.", len(results))
        return list(results)

    kept = [result for index, result in enumerate(results, start=1) if f"S{index}" in kept_ids]
    dropped = len(results) - len(kept)
    if dropped:
        logger.info("Web relevance judge dropped %d of %d results.", dropped, len(results))
    return kept
