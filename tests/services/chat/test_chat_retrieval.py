"""Class-scoped retrieval and evidence decisions for the AI-61 chat path."""

from __future__ import annotations

import pytest

from app.services import chat_retrieval_service, rag_service
from app.services.embedding.gemini_embedding import GeminiEmbedding


@pytest.fixture(autouse=True)
def query_embedding(monkeypatch):
    monkeypatch.setattr(
        "app.services.embedding.gemini_embedding.GeminiEmbedding.__init__", lambda self, **_: None
    )
    monkeypatch.setattr(GeminiEmbedding, "embed_query", lambda self, query: [0.1])


def _chunk(content: str, *, score: float, name: str) -> rag_service.ScoredChunk:
    return rag_service.ScoredChunk(
        content=content,
        score=score,
        metadata={"document_id": name, "file_name": f"{name}.pdf", "page_number": 1},
    )


def test_low_cosine_score_can_still_answer_when_reranked_evidence_is_sufficient(
    monkeypatch,
) -> None:
    """A relevant chunk below AI-65's cosine threshold should reach evidence review."""
    candidate = _chunk(
        "Water evaporates, condenses, and returns as precipitation.",
        score=0.774,
        name="water-cycle",
    )
    calls: dict[str, object] = {}

    def retrieve(db, *, question, class_id, top_k=None, query_vector=None):
        calls.update(question=question, class_id=class_id, top_k=top_k)
        assert query_vector == [0.1]
        return [candidate]

    def rerank(question, chunks, *, top_k=None):
        calls["rerank_question"] = question
        return list(chunks)

    monkeypatch.setattr(rag_service, "retrieve_class_chunks", retrieve)
    monkeypatch.setattr(rag_service, "get_retrieval_threshold", lambda db: 0.75)
    monkeypatch.setattr(chat_retrieval_service, "rerank_chunks", rerank)

    decision = chat_retrieval_service.retrieve_for_chat(
        object(),
        question="What are the main stages of the water cycle?",
        class_id="class-a",
    )

    assert decision.source == rag_service.SOURCE_CURRICULUM
    assert decision.top_score == 0.774
    assert decision.chunks == (candidate,)
    assert calls["class_id"] == "class-a"
    assert calls["top_k"] > 1


def test_low_score_hit_pulls_bounded_adjacent_queue_continuation(monkeypatch) -> None:
    """A low-score queue hit must expose its neighbouring chunks to strict evaluation."""
    corrupted_section = (
        "4: Right subtree<br>23<br> and left subtree<br>#3: Left subtree<br>"
        "14 31<br> no right subtree<br>#2: Right subtree 7<br> no left subtree<br>"
        "#1: Leaf Node 9<br><!-- End of picture text --> > Queues"
    )

    def chunk(
        content: str,
        *,
        score: float,
        chunk_index: int,
        page: int,
        section: str = corrupted_section,
        document_id: str = "dsa-doc",
    ) -> rag_service.ScoredChunk:
        return rag_service.ScoredChunk(
            content=content,
            score=score,
            metadata={
                "document_id": document_id,
                "file_name": "Dsa.pdf",
                "page_number": page,
                "section_path": section,
                "chunk_index": chunk_index,
            },
        )

    queue_184 = chunk(
        "Queue prerequisite",
        score=0.9,
        chunk_index=184,
        page=58,
        section=f"{corrupted_section.rsplit(' > ', 1)[0]} > Sets > 5.3 Summary",
    )
    queue_185 = chunk("Queue steps 1-7", score=0.9, chunk_index=185, page=59)
    queue_186 = chunk("Queue step 8", score=0.9, chunk_index=186, page=59)
    queue_187 = chunk("Queue steps 9-10", score=0.9, chunk_index=187, page=60)
    queue_188 = chunk(
        "Queue follow-up",
        score=0.9,
        chunk_index=188,
        page=60,
        section=f"{corrupted_section} > 6.1 A standard queue",
    )
    fifo_chunks = [
        chunk(
            f"FIFO example {index}",
            score=0.9,
            chunk_index=100 + index,
            page=40,
            section="FIFO",
            document_id="dsa-doc",
        )
        for index in range(5)
    ]
    candidates = [
        queue_185,
        *fifo_chunks,
        queue_186,
        queue_187,
        queue_184,
        queue_188,
    ]
    rerank_scores = {
        queue_185.content: 0.0721395,
        fifo_chunks[0].content: 0.071,
        fifo_chunks[1].content: 0.070,
        fifo_chunks[2].content: 0.069,
        fifo_chunks[3].content: 0.068,
        fifo_chunks[4].content: 0.067,
        queue_186.content: 0.05,
        queue_187.content: 0.04,
        queue_184.content: 0.03,
        queue_188.content: 0.02,
    }

    def rerank(_question, chunks, *, top_k=None):
        return sorted(
            (
                rag_service.ScoredChunk(
                    content=item.content,
                    score=rerank_scores[item.content],
                    metadata=item.metadata,
                )
                for item in chunks
            ),
            key=lambda item: item.score,
            reverse=True,
        )

    monkeypatch.setattr(rag_service, "retrieve_class_chunks", lambda *a, **k: candidates)
    monkeypatch.setattr(rag_service, "get_retrieval_threshold", lambda db: 0.8)
    monkeypatch.setattr(rag_service, "get_unrelated_threshold", lambda db: 0.05)
    monkeypatch.setattr(chat_retrieval_service, "rerank_chunks", rerank)

    decision = chat_retrieval_service.retrieve_for_chat(
        object(), question="Show the queue enqueue/dequeue example", class_id="class-a"
    )

    selected = {item.content for item in decision.chunks}
    assert {"Queue steps 1-7", "Queue step 8", "Queue steps 9-10"} <= selected
    assert "Queue prerequisite" not in selected
    assert "Queue follow-up" not in selected
    assert len(decision.chunks) == 8
    assert decision.top_score == 0.0721395
    assert decision.source == rag_service.SOURCE_INTERNET


def test_low_score_continuation_preserves_plain_picture_text_and_lowercase_generic_section(monkeypatch) -> None:
    section = "Picture Text > Stack <p>"

    def chunk(content: str, *, index: int, section_path: str, document_id: str) -> rag_service.ScoredChunk:
        return rag_service.ScoredChunk(
            content=content,
            score=0.9,
            metadata={
                "document_id": document_id,
                "file_name": "Dsa.pdf",
                "page_number": 7,
                "section_path": section_path,
                "chunk_index": index,
            },
        )

    anchor = chunk("Picture section anchor", index=10, section_path=section, document_id="picture-doc")
    continuation = chunk(
        "Picture section continuation", index=11, section_path=section, document_id="picture-doc"
    )
    fillers = [
        chunk(
            f"Filler {index}",
            index=100 + index,
            section_path="FIFO",
            document_id="fifo-doc",
        )
        for index in range(5)
    ]
    candidates = [anchor, *fillers, continuation]
    scores = {
        anchor.content: 0.07,
        **{filler.content: 0.06 - index * 0.001 for index, filler in enumerate(fillers)},
        continuation.content: 0.01,
    }

    def rerank(_question, chunks, *, top_k=None):
        return sorted(
            (
                rag_service.ScoredChunk(
                    content=item.content,
                    score=scores[item.content],
                    metadata=item.metadata,
                )
                for item in chunks
            ),
            key=lambda item: item.score,
            reverse=True,
        )

    monkeypatch.setattr(rag_service, "retrieve_class_chunks", lambda *a, **k: candidates)
    monkeypatch.setattr(rag_service, "get_retrieval_threshold", lambda db: 0.8)
    monkeypatch.setattr(rag_service, "get_unrelated_threshold", lambda db: 0.01)
    monkeypatch.setattr(chat_retrieval_service, "rerank_chunks", rerank)

    decision = chat_retrieval_service.retrieve_for_chat(
        object(), question="Show the picture text stack overview", class_id="class-a"
    )

    assert "Picture section anchor" in {item.content for item in decision.chunks}
    assert "Picture section continuation" in {item.content for item in decision.chunks}
    assert len(decision.chunks) == 7


def test_retrieval_returns_no_source_when_no_live_class_chunks(monkeypatch) -> None:
    monkeypatch.setattr(rag_service, "retrieve_class_chunks", lambda *a, **k: [])
    monkeypatch.setattr(rag_service, "get_retrieval_threshold", lambda db: 0.8)

    decision = chat_retrieval_service.retrieve_for_chat(
        object(), question="Explain this", class_id="class-a"
    )

    assert decision.source == chat_retrieval_service.SOURCE_NONE
    assert decision.chunks == ()
    assert decision.top_score is None


def test_failed_query_embedding_does_not_reenter_embedding_via_vector_store(monkeypatch):
    error = RuntimeError("429 RESOURCE_EXHAUSTED: requests per day")

    def fail_embedding(self, question):
        raise error

    def unexpected_text_search(*args, **kwargs):
        pytest.fail("A text search would start another embedding attempt budget")

    monkeypatch.setattr(GeminiEmbedding, "embed_query", fail_embedding)
    monkeypatch.setattr(rag_service, "retrieve_class_chunks", unexpected_text_search)
    monkeypatch.setattr(rag_service, "get_retrieval_threshold", lambda db: 0.8)

    with pytest.raises(RuntimeError) as raised:
        chat_retrieval_service.retrieve_for_chat(object(), question="Explain this", class_id="a")

    assert raised.value is error


def test_fail_fast_skips_rerank_when_top_candidate_below_unrelated_threshold(
    monkeypatch,
) -> None:
    """When the best vector candidate is below unrelated_threshold, skip Cross-Encoder."""
    low_candidate = _chunk("Unrelated text", score=0.42, name="doc-1")
    rerank_called = False

    def fake_rerank(*args, **kwargs):
        nonlocal rerank_called
        rerank_called = True
        return [low_candidate]

    monkeypatch.setattr(rag_service, "retrieve_class_chunks", lambda *a, **k: [low_candidate])
    monkeypatch.setattr(rag_service, "get_retrieval_threshold", lambda db: 0.75)
    monkeypatch.setattr(rag_service, "get_unrelated_threshold", lambda db: 0.65)
    monkeypatch.setattr(chat_retrieval_service, "rerank_chunks", fake_rerank)

    decision = chat_retrieval_service.retrieve_for_chat(
        object(), question="What should I have for dinner?", class_id="class-a"
    )

    assert not rerank_called, "Cross-Encoder reranker should NOT be called for off-topic query"
    assert decision.source == rag_service.SOURCE_UNRELATED
    assert decision.chunks == ()
    assert decision.top_score == 0.42


def test_retrieval_returns_early_on_empty_or_whitespace_question(monkeypatch) -> None:
    """When question is empty or whitespace, retrieval exits immediately without querying vector DB."""
    called = False

    def fake_retrieve(*a, **k):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(rag_service, "retrieve_class_chunks", fake_retrieve)
    monkeypatch.setattr(rag_service, "get_retrieval_threshold", lambda db: 0.8)
    monkeypatch.setattr(rag_service, "get_unrelated_threshold", lambda db: 0.3)

    decision = chat_retrieval_service.retrieve_for_chat(
        object(), question="   ", class_id="class-a"
    )

    assert not called
    assert decision.source == chat_retrieval_service.SOURCE_NONE
    assert decision.chunks == ()
    assert decision.top_score is None


def test_rrf_candidate_bypasses_cosine_fail_fast_and_reaches_cross_encoder(
    monkeypatch,
) -> None:
    """BM25-rescued RRF candidates (< unrelated_threshold) must reach Cross-Encoder."""
    rrf_candidate = rag_service.ScoredChunk(
        content="Use re.sub(pattern, repl, string) to substitute regex matches.",
        score=0.3333,
        metadata={"document_id": "doc-regex", "file_name": "regex.pdf", "page_number": 3},
        score_kind="rrf",
    )
    rerank_called = False

    def fake_rerank(question, chunks, *, top_k=None):
        nonlocal rerank_called
        rerank_called = True
        return [
            rag_service.ScoredChunk(
                content=chunks[0].content,
                score=0.91,
                metadata=chunks[0].metadata,
                score_kind="rerank",
            )
        ]

    monkeypatch.setattr(rag_service, "retrieve_class_chunks", lambda *a, **k: [rrf_candidate])
    monkeypatch.setattr(rag_service, "get_retrieval_threshold", lambda db: 0.45)
    monkeypatch.setattr(rag_service, "get_unrelated_threshold", lambda db: 0.45)
    monkeypatch.setattr(chat_retrieval_service, "rerank_chunks", fake_rerank)

    decision = chat_retrieval_service.retrieve_for_chat(
        object(), question="What does re.sub do?", class_id="class-a"
    )

    assert rerank_called is True
    assert decision.source == rag_service.SOURCE_CURRICULUM
    assert decision.top_score == pytest.approx(0.91)
    assert len(decision.chunks) == 1


def test_rrf_off_topic_candidate_is_still_rejected_after_cross_encoder(
    monkeypatch,
) -> None:
    """An off-topic RRF hit (score 0.5) is still rejected once Cross-Encoder scores it low."""
    rrf_candidate = rag_service.ScoredChunk(
        content="Python lists are mutable sequences.",
        score=0.5,
        metadata={"document_id": "doc-1", "file_name": "lists.pdf", "page_number": 1},
        score_kind="rrf",
    )

    def fake_rerank(question, chunks, *, top_k=None):
        return [
            rag_service.ScoredChunk(
                content=chunks[0].content,
                score=0.02,
                metadata=chunks[0].metadata,
                score_kind="rerank",
            )
        ]

    monkeypatch.setattr(rag_service, "retrieve_class_chunks", lambda *a, **k: [rrf_candidate])
    monkeypatch.setattr(rag_service, "get_retrieval_threshold", lambda db: 0.45)
    monkeypatch.setattr(rag_service, "get_unrelated_threshold", lambda db: 0.45)
    monkeypatch.setattr(chat_retrieval_service, "rerank_chunks", fake_rerank)

    decision = chat_retrieval_service.retrieve_for_chat(
        object(), question="What is the capital of France?", class_id="class-a"
    )

    assert decision.source == rag_service.SOURCE_UNRELATED
    assert decision.top_score == pytest.approx(0.02)


