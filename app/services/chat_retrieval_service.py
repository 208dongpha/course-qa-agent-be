
"""Class-scoped retrieval and reranking for the AI-61 document chat."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.services import rag_service
from app.services.rag_service import RetrievalDecision, ScoredChunk
from app.services.reranker_service import (
    RERANK_CANDIDATES,
    RERANK_TOP_K,
    calculate_margin,
    count_clusters,
    rerank_chunks,
)
from app.services.section_path import section_path_from_metadata

logger = logging.getLogger(__name__)
SOURCE_NONE = "none"
MAX_LOW_SCORE_CONTINUATION_PER_HIT = 2
MAX_LOW_SCORE_CONTINUATION_TOTAL = 4
MAX_LOW_SCORE_CHUNK_DISTANCE = 2
NO_DOCUMENT_EVIDENCE_MESSAGE = (
    "I could not find enough supporting information in this class's indexed "
    "documents. Please rephrase your question or ask your trainer to add the material."
)


def _chunk_index(metadata: dict[str, Any] | None) -> int | None:
    if not metadata:
        return None
    try:
        return int(metadata.get("chunk_index"))
    except (TypeError, ValueError):
        return None


def _add_low_score_continuation(
    selected: list[ScoredChunk],
    ranked: list[ScoredChunk],
    *,
    threshold_high: float,
) -> list[ScoredChunk]:
    """Add a bounded adjacent chunk window for low-score selected hits.

    A relevant section can be split across chunks that the reranker scores below
    the global high threshold. Keep the thresholds and source routing unchanged,
    but let the strict-source evaluator see the neighbouring chunks of the same
    document/section (nearest first, capped) instead of only a fragment.
    """

    included = {chunk.content for chunk in selected}
    extras: list[ScoredChunk] = []
    for top_chunk in selected:
        if top_chunk.score is not None and top_chunk.score >= threshold_high:
            continue
        meta = top_chunk.metadata or {}
        document_id = meta.get("document_id")
        section = section_path_from_metadata(meta)
        anchor_index = _chunk_index(meta)
        if not document_id or not section or anchor_index is None:
            continue

        neighbours: list[tuple[int, int, int, ScoredChunk]] = []
        for candidate in ranked:
            if candidate.content in included:
                continue
            candidate_meta = candidate.metadata or {}
            if candidate_meta.get("document_id") != document_id:
                continue
            if section_path_from_metadata(candidate_meta) != section:
                continue
            candidate_index = _chunk_index(candidate_meta)
            if candidate_index is None:
                continue
            distance = abs(candidate_index - anchor_index)
            if distance > MAX_LOW_SCORE_CHUNK_DISTANCE:
                continue
            # On a tie prefer the continuation after the anchor (steps 1..7 -> 8..10).
            neighbours.append(
                (distance, 0 if candidate_index > anchor_index else 1, candidate_index, candidate)
            )

        neighbours.sort(key=lambda item: item[:3])
        added = 0
        for _distance, _direction, _index, candidate in neighbours:
            if candidate.content in included:
                continue
            extras.append(candidate)
            included.add(candidate.content)
            added += 1
            if (
                added >= MAX_LOW_SCORE_CONTINUATION_PER_HIT
                or len(extras) >= MAX_LOW_SCORE_CONTINUATION_TOTAL
            ):
                break
        if len(extras) >= MAX_LOW_SCORE_CONTINUATION_TOTAL:
            break

    return selected + extras


def retrieve_for_chat(
    db: Session,
    *,
    question: str,
    class_id: uuid.UUID | str,
    search_query_en: str | None = None,
) -> RetrievalDecision:
    """Retrieve broadly, rerank, and retain only evidence from indexed class docs."""

    threshold_high = rag_service.get_retrieval_threshold(db)
    threshold_low = rag_service.get_unrelated_threshold(db)
    query_vector: list[float] | None = None
    if not question or not question.strip():
        return RetrievalDecision(
            question=question,
            class_id=str(class_id),
            threshold=threshold_high,
            unrelated_threshold=threshold_low,
            top_score=None,
            source=SOURCE_NONE,
            chunks=(),
        )
    try:
        try:
            from app.services.embedding.gemini_embedding import GeminiEmbedding
            query_vector = GeminiEmbedding(db=db).embed_query(question)
        except Exception:
            logger.warning("Pre-computing query embedding failed; falling back to text query.", exc_info=True)
            query_vector = None

        retrieval_kwargs: dict[str, Any] = {
            "question": question,
            "class_id": class_id,
            "top_k": RERANK_CANDIDATES,
        }
        if query_vector is not None:
            import inspect
            sig = inspect.signature(rag_service.retrieve_class_chunks)
            if "query_vector" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                retrieval_kwargs["query_vector"] = query_vector

        candidates = rag_service.retrieve_class_chunks(db, **retrieval_kwargs)
        if search_query_en and search_query_en.strip() and search_query_en.strip().lower() != question.strip().lower():
            try:
                en_candidates = rag_service.retrieve_class_chunks(
                    db,
                    question=search_query_en.strip(),
                    class_id=class_id,
                    top_k=RERANK_CANDIDATES,
                )
                seen_keys: set[tuple[str, int | None, str]] = set()
                merged: list[ScoredChunk] = []
                for c in candidates + en_candidates:
                    key = (c.content[:100], c.page, c.document_id)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        merged.append(c)
                candidates = sorted(merged, key=lambda item: item.score, reverse=True)[:RERANK_CANDIDATES]
            except Exception:
                logger.warning("English retrieval expansion failed; proceeding with base candidates.", exc_info=True)

        if not candidates:
            return RetrievalDecision(
                question=question,
                class_id=str(class_id),
                threshold=threshold_high,
                unrelated_threshold=threshold_low,
                top_score=None,
                source=SOURCE_NONE,
                chunks=(),
                query_vector=tuple(query_vector) if query_vector else (),
            )

        top_candidate_score = candidates[0].score
        # Fail-fast optimization: if the best candidate is already below the lower
        # threshold, exit immediately as unrelated without running the heavy
        # PyTorch Cross-Encoder transformer model on CPU.
        if top_candidate_score is not None and top_candidate_score < threshold_low:
            return RetrievalDecision(
                question=question,
                class_id=str(class_id),
                threshold=threshold_high,
                unrelated_threshold=threshold_low,
                top_score=top_candidate_score,
                source=rag_service.SOURCE_UNRELATED,
                chunks=(),
                query_vector=tuple(query_vector) if query_vector else (),
            )

        ranked_candidates = rerank_chunks(question, candidates, top_k=len(candidates))
        if search_query_en and search_query_en.strip() and search_query_en.strip().lower() != question.strip().lower():
            try:
                ranked_en = rerank_chunks(search_query_en.strip(), candidates, top_k=len(candidates))
                en_scores = {c.content: c.score for c in ranked_en}
                combined = []
                for c in ranked_candidates:
                    en_score = en_scores.get(c.content, 0.0)
                    best_score = max(c.score, en_score)
                    combined.append(ScoredChunk(content=c.content, score=best_score, metadata=c.metadata))
                ranked_candidates = sorted(combined, key=lambda item: item.score, reverse=True)
            except Exception:
                logger.warning("English rerank expansion failed; proceeding with base reranked chunks.", exc_info=True)

        selected_chunks = list(ranked_candidates[:RERANK_TOP_K])
        # Sibling continuity: if a top-scoring chunk belongs to a multi-chunk section,
        # pull its sibling chunks from the remaining candidates so complete lists/sections
        # are not fragmented across chunks.
        included_contents = {c.content for c in selected_chunks}
        for top_c in list(selected_chunks):
            if top_c.score is not None and top_c.score >= threshold_high:
                top_sec = section_path_from_metadata(top_c.metadata)
                top_doc = (top_c.metadata or {}).get("document_id")
                if top_sec and top_doc:
                    for sibling in ranked_candidates[RERANK_TOP_K:]:
                        sib_meta = sibling.metadata or {}
                        if (
                            sib_meta.get("document_id") == top_doc
                            and section_path_from_metadata(sib_meta) == top_sec
                            and sibling.content not in included_contents
                        ):
                            selected_chunks.append(sibling)
                            included_contents.add(sibling.content)

        selected_chunks = _add_low_score_continuation(
            selected_chunks,
            ranked_candidates,
            threshold_high=threshold_high,
        )

        # Sort chunks in natural document reading order for coherent LLM context
        chunks = sorted(
            selected_chunks,
            key=lambda c: (
                str((c.metadata or {}).get("document_id", "")),
                c.page if c.page is not None else 0,
                (c.metadata or {}).get("chunk_index", 0),
            ),
        )
        cluster_count = count_clusters(ranked_candidates, (threshold_high + threshold_low) / 2.0)
        margin = calculate_margin(ranked_candidates)
    except Exception:
        logger.warning("Class retrieval or Cross Encoder reranking failed.", exc_info=True)
        raise

    top_score = max((chunk.score for chunk in chunks), default=None)
    if not chunks:
        source = SOURCE_NONE
    elif top_score is not None and top_score >= threshold_high:
        source = rag_service.SOURCE_CURRICULUM
    elif top_score is not None and top_score >= threshold_low:
        source = rag_service.SOURCE_INTERNET
    else:
        source = rag_service.SOURCE_UNRELATED

    return RetrievalDecision(
        question=question,
        class_id=str(class_id),
        threshold=threshold_high,
        unrelated_threshold=threshold_low,
        top_score=top_score,
        source=source,
        chunks=tuple(chunks),
        cluster_count=cluster_count,
        margin=margin,
        query_vector=tuple(query_vector) if query_vector else (),
    )
