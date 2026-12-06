"""Qdrant vector store service."""

import copy
import hashlib
import logging
import sys
import tempfile
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_qdrant import QdrantVectorStore
from qdrant_client import QdrantClient

_REAL_QDRANT_CLIENT_TYPE = QdrantClient
from qdrant_client.http.models import (
    CollectionInfo,
    Distance,
    FieldCondition,
    Filter,
    Fusion,
    FusionQuery,
    MatchValue,
    Modifier,
    PayloadSchemaType,
    PointStruct,
    PointVectors,
    Prefetch,
    SparseVectorParams,
    VectorParams,
)
from tenacity import RetryError, retry, retry_if_exception, stop_after_attempt, wait_exponential

from app.config.config import settings
from app.services.ingestion.chunker import build_chunk_context
from app.services.vector_store.bm25_sparse import (
    BM25_VECTOR_NAME,
    encode_bm25_document,
    encode_bm25_query,
)

logger = logging.getLogger(__name__)

DEFAULT_UPSERT_BATCH_SIZE = 64
HYBRID_MIN_PREFETCH_LIMIT = 20

# Payload fields used in filters (purge, clone, class-scoped retrieval). Qdrant
# rejects a filtered request when the field has no index, so they are created
# alongside the collection rather than left to whoever populated it.
INDEXED_PAYLOAD_FIELDS = ("metadata.document_id", "metadata.class_id")

_MIGRATION_THREAD_LOCK = threading.Lock()


@contextmanager
def _hybrid_migration_lock(collection_name: str) -> Iterator[None]:
    """Serialize hybrid collection migrations across threads and local processes."""
    lock_hash = hashlib.blake2b(collection_name.encode("utf-8"), digest_size=8).hexdigest()
    lock_path = Path(tempfile.gettempdir()) / f"qdrant-hybrid-mig-{lock_hash}.lock"
    with _MIGRATION_THREAD_LOCK:
        try:
            import fcntl
        except ImportError:
            yield
            return
        with lock_path.open("a+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _collection_vector_size(info: CollectionInfo, default_size: int) -> int:
    vectors_cfg = info.config.params.vectors
    return int(vectors_cfg.size) if isinstance(vectors_cfg, VectorParams) else default_size


def _restore_from_staging(
    client: QdrantClient,
    staging_name: str,
    collection_name: str,
    default_size: int,
) -> int:
    """Restore points from a staging collection and remove staging only after verification."""
    staging_info = client.get_collection(staging_name)
    if not isinstance(staging_info, CollectionInfo):
        return 0
    resolved_size = _collection_vector_size(staging_info, default_size)
    staged_count = client.count(collection_name=staging_name, exact=True).count
    if not client.collection_exists(collection_name):
        _create_hybrid_collection(client, collection_name, resolved_size)
    else:
        _ensure_payload_indexes(client, collection_name)
    restored = _copy_collection_points(client, staging_name, collection_name, add_bm25=False)
    target_count = client.count(collection_name=collection_name, exact=True).count
    if restored != staged_count or target_count < staged_count:
        raise RuntimeError(
            f"Restore verification failed for '{collection_name}': "
            f"expected {staged_count} points, copied {restored}, target has {target_count}."
        )
    client.delete_collection(staging_name)
    return restored


def _extract_dense_vector(raw_vector: object) -> list[float] | None:
    """Return the unnamed dense vector list from either flat or named Qdrant vector storage."""
    if isinstance(raw_vector, dict):
        dense = raw_vector.get("")
        return list(dense) if isinstance(dense, list) else None
    if isinstance(raw_vector, list):
        return list(raw_vector)
    return None


def _build_point_bm25_text(payload: dict | None) -> str:
    """Reconstruct contextual text from a stored Qdrant payload without re-parsing files."""
    if not isinstance(payload, dict):
        return ""
    page_content = payload.get("page_content") or ""
    if not isinstance(page_content, str):
        return ""
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    return build_chunk_context(page_content, metadata)


def _create_hybrid_collection(
    client: QdrantClient,
    collection_name: str,
    vector_size: int,
) -> None:
    """Create a Qdrant collection configured for unnamed dense Cosine + BM25 sparse IDF."""
    client.create_collection(
        collection_name=collection_name,
        vectors_config=VectorParams(size=vector_size, distance=Distance.COSINE),
        sparse_vectors_config={
            BM25_VECTOR_NAME: SparseVectorParams(modifier=Modifier.IDF),
        },
    )
    _ensure_payload_indexes(client, collection_name)


def _ensure_payload_indexes(client: QdrantClient, collection_name: str) -> None:
    existing = set(client.get_collection(collection_name).payload_schema)
    for field in INDEXED_PAYLOAD_FIELDS:
        if field in existing:
            continue
        logger.info("Creating Qdrant payload index on '%s'", field)
        client.create_payload_index(
            collection_name=collection_name,
            field_name=field,
            field_schema=PayloadSchemaType.KEYWORD,
            wait=True,
        )


def _copy_collection_points(
    client: QdrantClient,
    source_name: str,
    target_name: str,
    *,
    add_bm25: bool,
) -> int:
    """Stream points in batches between collections, optionally computing BM25 sparse vectors."""
    copied = 0
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name=source_name,
            limit=DEFAULT_UPSERT_BATCH_SIZE,
            offset=offset,
            with_payload=True,
            with_vectors=True,
        )
        batch: list[PointStruct] = []
        for point in points:
            payload = copy.deepcopy(point.payload or {})
            if add_bm25:
                dense = _extract_dense_vector(point.vector)
                if dense is None:
                    continue
                sparse = encode_bm25_document(_build_point_bm25_text(payload))
                vector: object = (
                    {"": dense, BM25_VECTOR_NAME: sparse} if sparse.indices else {"": dense}
                )
            else:
                vector = point.vector
            batch.append(PointStruct(id=point.id, vector=vector, payload=payload))
        if batch:
            client.upsert(collection_name=target_name, points=batch, wait=True)
            copied += len(batch)
        if offset is None:
            break
    return copied


def ensure_hybrid_collection(
    client: QdrantClient,
    collection_name: str,
    vector_size: int,
    *,
    known_exists: bool | None = None,
) -> int:
    """Upgrade a legacy dense-only Qdrant collection to dense+BM25 without re-embedding.

    Qdrant does not permit adding a new sparse vector name to an existing collection
    via ``update_collection``. When a real ``CollectionInfo`` lacks ``bm25``, this
    streams existing dense vectors and payloads into a staging collection with BM25
    sparse vectors computed locally (0 Gemini API calls), swaps cleanly, and deletes
    the staging collection only after verifying point counts. Concurrent callers are
    serialized and interrupted restores resume automatically from staging.
    """
    staging_name = f"{collection_name}__bm25_mig"
    with _hybrid_migration_lock(collection_name):
        exists = (
            known_exists
            if known_exists is not None
            else client.collection_exists(collection_name)
        )
        if not exists:
            if isinstance(client, _REAL_QDRANT_CLIENT_TYPE) and client.collection_exists(
                staging_name
            ):
                logger.warning(
                    "Recovering missing Qdrant collection '%s' from staging '%s'.",
                    collection_name,
                    staging_name,
                )
                return _restore_from_staging(client, staging_name, collection_name, vector_size)
            return 0

        info = client.get_collection(collection_name)
        if not isinstance(info, CollectionInfo):
            return 0

        sparse_cfg = info.config.params.sparse_vectors or {}
        if BM25_VECTOR_NAME in sparse_cfg:
            if client.collection_exists(staging_name):
                logger.warning(
                    "Resuming interrupted hybrid restore for '%s' from staging '%s'.",
                    collection_name,
                    staging_name,
                )
                return _restore_from_staging(client, staging_name, collection_name, vector_size)
            return 0

        resolved_size = _collection_vector_size(info, vector_size)
        point_count = client.count(collection_name=collection_name, exact=True).count
        logger.info(
            "Migrating legacy dense-only Qdrant collection '%s' (%d points) to hybrid dense+BM25.",
            collection_name,
            point_count,
        )
        if point_count == 0:
            client.delete_collection(collection_name)
            _create_hybrid_collection(client, collection_name, resolved_size)
            return 0

        if client.collection_exists(staging_name):
            client.delete_collection(staging_name)
        _create_hybrid_collection(client, staging_name, resolved_size)
        migrated = _copy_collection_points(client, collection_name, staging_name, add_bm25=True)
        staged_count = client.count(collection_name=staging_name, exact=True).count
        if staged_count != migrated:
            raise RuntimeError(
                f"Staging verification failed for '{collection_name}': "
                f"expected {migrated} points, got {staged_count}."
            )

        client.delete_collection(collection_name)
        restored = _restore_from_staging(client, staging_name, collection_name, resolved_size)
        logger.info(
            "Completed zero-quota hybrid migration for '%s' (%d points).",
            collection_name,
            restored,
        )
        return restored


def backfill_missing_bm25_vectors(client: QdrantClient, collection_name: str) -> int:
    """Populate missing ``bm25`` sparse vectors on points in an already-hybrid collection."""
    if not client.collection_exists(collection_name):
        return 0
    info = client.get_collection(collection_name)
    if not isinstance(info, CollectionInfo):
        return 0
    if BM25_VECTOR_NAME not in (info.config.params.sparse_vectors or {}):
        return 0

    updated = 0
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name=collection_name,
            limit=DEFAULT_UPSERT_BATCH_SIZE,
            offset=offset,
            with_payload=True,
            with_vectors=True,
        )
        updates: list[PointVectors] = []
        for point in points:
            if isinstance(point.vector, dict) and BM25_VECTOR_NAME in point.vector:
                continue
            sparse = encode_bm25_document(_build_point_bm25_text(point.payload))
            if not sparse.indices:
                continue
            updates.append(PointVectors(id=point.id, vector={BM25_VECTOR_NAME: sparse}))
        if updates:
            client.update_vectors(collection_name=collection_name, points=updates, wait=True)
            updated += len(updates)
        if offset is None:
            break
    return updated


def ensure_default_hybrid_collection(
    *,
    url: str | None = None,
    collection_name: str | None = None,
    api_key: str | None = None,
    vector_size: int | None = None,
    client: QdrantClient | None = None,
) -> int:
    """Startup/CLI helper to upgrade and backfill the configured Qdrant collection."""
    if client is None and "pytest" in sys.modules:
        return 0
    url = url or settings.qdrant_url
    collection_name = collection_name or settings.collection_name
    api_key = api_key if api_key is not None else settings.qdrant_api_key
    vector_size = vector_size or settings.vector_size
    if not url or not collection_name:
        return 0

    qdrant = client or QdrantClient(url=url, api_key=api_key)
    migrated = ensure_hybrid_collection(qdrant, collection_name, vector_size)
    backfilled = backfill_missing_bm25_vectors(qdrant, collection_name)
    return migrated + backfilled


def _is_retryable_qdrant_error(error: BaseException) -> bool:
    """Retry Qdrant failures without multiplying embedding retries."""
    if isinstance(error, RetryError):
        return False
    message = str(error).upper()
    return "RESOURCE_EXHAUSTED" not in message and "QUOTA" not in message


def delete_points_by_document_id(
    document_id: str,
    *,
    url: str | None = None,
    collection_name: str | None = None,
    api_key: str | None = None,
    client: QdrantClient | None = None,
) -> int:
    """Delete every point of one document from the shared collection.

    AI-39 (AC-01/AC-03): chunks carry ``document_id`` in the payload
    (``build_qdrant_payload``), so one filter removes the whole file.
    Returns how many points were removed (0 when the collection is missing
    or the document has no chunks). Idempotent — deleting twice is safe.
    """
    url = url or settings.qdrant_url
    collection_name = collection_name or settings.collection_name
    api_key = api_key if api_key is not None else settings.qdrant_api_key
    if not url or not collection_name:
        raise ValueError("qdrant_url and collection_name must be configured.")

    client = client or QdrantClient(url=url, api_key=api_key)
    if not client.collection_exists(collection_name):
        return 0

    selector = Filter(
        must=[
            FieldCondition(
                key="metadata.document_id",
                match=MatchValue(value=document_id),
            )
        ]
    )
    found = client.count(collection_name=collection_name, count_filter=selector, exact=True).count
    client.delete(collection_name=collection_name, points_selector=selector, wait=True)
    return found


def fetch_document_chunks(
    document_ids: Sequence[str],
    *,
    max_chars_per_document: int = 20000,
    url: str | None = None,
    collection_name: str | None = None,
    api_key: str | None = None,
    client: QdrantClient | None = None,
) -> dict[str, str]:
    """Return the indexed text of each document, keyed by document id.

    AI-200 needs the real material text so the generation prompt can be grounded
    and ``source_reference`` can be checked against something. The chunks are
    already in Qdrant, so this reads them back instead of re-parsing the uploaded
    files (the PDF loader pulls in heavyweight models). Documents with no chunks
    are absent from the result; the text of each document is capped at
    ``max_chars_per_document`` so one large file cannot flood the prompt.
    """
    wanted = [str(d) for d in document_ids]
    if not wanted:
        return {}

    url = url or settings.qdrant_url
    collection_name = collection_name or settings.collection_name
    api_key = api_key if api_key is not None else settings.qdrant_api_key
    if not url or not collection_name:
        raise ValueError("qdrant_url and collection_name must be configured.")

    client = client or QdrantClient(url=url, api_key=api_key)
    if not client.collection_exists(collection_name):
        return {}

    selector = Filter(
        should=[
            FieldCondition(
                key="metadata.document_id",
                match=MatchValue(value=doc_id),
            )
            for doc_id in wanted
        ]
    )

    texts: dict[str, list[str]] = {doc_id: [] for doc_id in wanted}
    sizes: dict[str, int] = {doc_id: 0 for doc_id in wanted}
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name=collection_name,
            scroll_filter=selector,
            limit=128,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for point in points:
            payload = point.payload or {}
            metadata = payload.get("metadata") or {}
            doc_id = str(metadata.get("document_id", ""))
            if doc_id not in texts:
                continue
            if sizes[doc_id] >= max_chars_per_document:
                continue
            content = payload.get("page_content") or ""
            if not isinstance(content, str) or not content.strip():
                continue
            remaining = max_chars_per_document - sizes[doc_id]
            texts[doc_id].append(content[:remaining])
            sizes[doc_id] += min(len(content), remaining)
        if offset is None:
            break

    return {doc_id: "\n\n".join(parts) for doc_id, parts in texts.items() if parts}


def clone_document_points(
    source_document_id: str,
    target_document_id: str,
    target_class_id: str,
    *,
    url: str | None = None,
    collection_name: str | None = None,
    api_key: str | None = None,
    client: QdrantClient | None = None,
    batch_size: int = 256,
) -> int:
    """Copy every indexed chunk of one document onto a new document id.

    Copying a class template must not re-run embeddings or approval. The
    source vectors are read as-is and re-upserted with the target ids in the
    payload, so answers from the new class resolve to its own document.
    """
    url = url or settings.qdrant_url
    collection_name = collection_name or settings.collection_name
    api_key = api_key if api_key is not None else settings.qdrant_api_key
    if not url or not collection_name:
        raise ValueError("qdrant_url and collection_name must be configured.")

    client = client or QdrantClient(url=url, api_key=api_key)
    if not client.collection_exists(collection_name):
        return 0

    selector = Filter(
        must=[
            FieldCondition(
                key="metadata.document_id",
                match=MatchValue(value=source_document_id),
            )
        ]
    )

    cloned: list[PointStruct] = []
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name=collection_name,
            scroll_filter=selector,
            limit=batch_size,
            offset=offset,
            with_payload=True,
            with_vectors=True,
        )
        for point in points:
            payload = copy.deepcopy(point.payload or {})
            metadata = payload.get("metadata")
            if not isinstance(metadata, dict):
                metadata = payload
            metadata["document_id"] = target_document_id
            metadata["class_id"] = target_class_id
            cloned.append(
                PointStruct(
                    id=str(uuid.uuid4()),
                    vector=point.vector,
                    payload=payload,
                )
            )
        if offset is None:
            break

    if not cloned:
        return 0

    client.upsert(collection_name=collection_name, points=cloned, wait=True)
    return len(cloned)


class QdrantStore:
    """Wrapper for Qdrant vector store with retry logic."""

    def __init__(
        self,
        embeddings: Embeddings,
        url: str | None = None,
        collection_name: str | None = None,
        api_key: str | None = None,
        vector_size: int | None = None,
    ) -> None:
        """Initialize the Qdrant store wrapper.

        Args:
            embeddings (Embeddings): The embedding model instance (e.g., GeminiEmbedding).
            url (str | None): Qdrant server URL. Defaults to settings.qdrant_url.
            collection_name (str | None): Name of the collection. Defaults to settings.collection_name.
            api_key (str | None): Qdrant API key (if needed). Defaults to settings.qdrant_api_key.
            vector_size (int | None): Dimension of the embeddings. Defaults to settings.vector_size.
        """
        url = url or settings.qdrant_url
        collection_name = collection_name or settings.collection_name
        api_key = api_key or settings.qdrant_api_key
        vector_size = vector_size or settings.vector_size

        if not url or not collection_name:
            raise ValueError("qdrant_url and collection_name must be configured.")

        self.client = QdrantClient(url=url, api_key=api_key)
        self.collection_name = collection_name
        self.embeddings = embeddings

        # Ensure collection exists before initializing QdrantVectorStore
        self._has_bm25 = True
        self._ensure_collection(vector_size)

        # Validate against the configured dimension without a provider call for dummy text.
        QdrantVectorStore._validate_collection_for_dense(
            client=self.client,
            collection_name=self.collection_name,
            vector_name=QdrantVectorStore.VECTOR_NAME,
            distance=Distance.COSINE,
            dense_embeddings=[0.0] * vector_size,
        )
        self.vector_store = QdrantVectorStore(
            client=self.client,
            collection_name=self.collection_name,
            embedding=self.embeddings,
            validate_collection_config=False,
        )

    def _ensure_collection(self, vector_size: int) -> None:
        """Create the collection if it does not exist and ensure hybrid BM25 schema.

        Args:
            vector_size (int): The dimension size of the vectors.
        """
        if not self.client.collection_exists(self.collection_name):
            recovered = 0
            if isinstance(self.client, _REAL_QDRANT_CLIENT_TYPE):
                recovered = ensure_hybrid_collection(
                    self.client, self.collection_name, vector_size, known_exists=False
                )
            if recovered == 0 and (
                not isinstance(self.client, _REAL_QDRANT_CLIENT_TYPE)
                or not self.client.collection_exists(self.collection_name)
            ):
                logger.info(
                    "Creating Qdrant collection '%s' with size %d (dense + BM25 sparse)",
                    self.collection_name,
                    vector_size,
                )
                self.client.create_collection(
                    collection_name=self.collection_name,
                    vectors_config=VectorParams(size=vector_size, distance=Distance.COSINE),
                    sparse_vectors_config={
                        BM25_VECTOR_NAME: SparseVectorParams(modifier=Modifier.IDF),
                    },
                )
            self._has_bm25 = True
        else:
            ensure_hybrid_collection(
                self.client, self.collection_name, vector_size, known_exists=True
            )
            info = self.client.get_collection(self.collection_name)
            if isinstance(info, CollectionInfo):
                self._has_bm25 = BM25_VECTOR_NAME in (info.config.params.sparse_vectors or {})
            else:
                self._has_bm25 = True

        _ensure_payload_indexes(self.client, self.collection_name)

    @retry(
        retry=retry_if_exception(_is_retryable_qdrant_error),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        stop=stop_after_attempt(5),
        before_sleep=lambda retry_state: logger.warning(
            "Retrying Qdrant upsert... Attempt %s. Error: %s",
            retry_state.attempt_number,
            getattr(retry_state.outcome, "exception", lambda: None)() or "unknown",
        ),
    )
    def _upsert_points(self, points: list[PointStruct]) -> None:
        self.client.upsert(collection_name=self.collection_name, points=points, wait=True)

    def add_documents(
        self,
        documents: list[Document],
        *,
        embedding_texts: list[str] | None = None,
    ) -> list[str]:
        """Upsert documents into Qdrant.

        Metadata from Document objects are automatically stored as payload (AC-02).
        Data is queryable immediately upon successful upsert (AC-03).
        If ``embedding_texts`` is provided, embeddings are computed from those texts
        while preserving the clean ``doc.page_content`` in Qdrant's payload for display.
        Upserts are sent in batches so large documents do not exceed Qdrant's request
        size limit; the embedder keeps its own provider-level batching and pacing.

        Args:
            documents (list[Document]): List of Langchain Document objects to upsert.
            embedding_texts (list[str] | None): Optional contextual text strings to embed.

        Returns:
            list[str]: A list of generated vector IDs.

        Raises:
            ValueError: If ``embedding_texts`` does not match ``documents``.
        """
        if embedding_texts is not None and len(embedding_texts) != len(documents):
            raise ValueError("embedding_texts must have the same length as documents.")
        if not documents:
            return []

        if embedding_texts is None:
            embedding_texts = [doc.page_content for doc in documents]
            point_ids = [doc.id or uuid.uuid4().hex for doc in documents]
        else:
            point_ids = [uuid.uuid4().hex for _ in documents]

        # Embed once so the embedder can apply its own provider pacing; only the
        # Qdrant upsert is batched.
        vectors = self.embeddings.embed_documents(embedding_texts)
        sparse_vectors = (
            [encode_bm25_document(text) for text in embedding_texts]
            if getattr(self, "_has_bm25", True)
            else None
        )
        for start in range(0, len(documents), DEFAULT_UPSERT_BATCH_SIZE):
            batch_docs = documents[start : start + DEFAULT_UPSERT_BATCH_SIZE]
            batch_ids = point_ids[start : start + DEFAULT_UPSERT_BATCH_SIZE]
            batch_vectors = vectors[start : start + DEFAULT_UPSERT_BATCH_SIZE]
            batch_sparse = (
                sparse_vectors[start : start + DEFAULT_UPSERT_BATCH_SIZE]
                if sparse_vectors is not None
                else [None] * len(batch_docs)
            )
            points = [
                PointStruct(
                    id=p_id,
                    vector=(
                        {"": vec, BM25_VECTOR_NAME: sp}
                        if sp is not None and sp.indices
                        else ({"": vec} if sparse_vectors is not None else vec)
                    ),
                    payload={
                        self.vector_store.content_payload_key: doc.page_content,
                        self.vector_store.metadata_payload_key: doc.metadata,
                    },
                )
                for p_id, vec, sp, doc in zip(
                    batch_ids, batch_vectors, batch_sparse, batch_docs, strict=True
                )
            ]
            self._upsert_points(points)
        return [str(p_id) for p_id in point_ids]

    def similarity_search(self, query: str, k: int | None = None) -> list[Document]:
        """Perform semantic search on the vector store.

        Args:
            query (str): The text query to search for.
            k (int | None): Number of documents to return. Defaults to settings.retriever_top_k.

        Returns:
            list[Document]: The top k most similar documents from the vector store.
        """
        return [document for document, _ in self.similarity_search_with_score(query, k=k)]

    def similarity_search_with_score(
        self,
        query: str,
        k: int | None = None,
        *,
        class_id: str | None = None,
    ) -> list[tuple[Document, float]]:
        """Return ``(chunk, score)`` pairs so callers can apply a threshold.

        AI-65 (AC-01): retrieval always runs class-scoped. The ``class_id``
        payload filter matches ``build_qdrant_payload``, so a student can
        never retrieve another class's material. The score is the Qdrant
        cosine similarity for the configured collection.

        Args:
            query (str): The natural-language question.
            k (int | None): Number of chunks to return. Defaults to settings.retriever_top_k.
            class_id (str | None): Only return chunks of this class when provided.

        Returns:
            list[tuple[Document, float]]: Chunks paired with their similarity score.
        """
        embedding = self.embeddings.embed_query(query)
        return self.similarity_search_by_vector_with_score(embedding, k=k, class_id=class_id)

    @retry(
        wait=wait_exponential(multiplier=1, min=2, max=10),
        stop=stop_after_attempt(5),
        before_sleep=lambda retry_state: logger.warning(
            "Retrying Qdrant vector scored search... Attempt %s. Error: %s",
            retry_state.attempt_number,
            getattr(retry_state.outcome, "exception", lambda: None)() or "unknown error",
        ),
    )
    def similarity_search_by_vector_with_score(
        self,
        embedding: list[float],
        k: int | None = None,
        *,
        class_id: str | None = None,
    ) -> list[tuple[Document, float]]:
        """Return ``(chunk, score)`` pairs using a pre-computed vector.

        AI-91 (AC-01): Reuses query embedding from retrieval to avoid calling
        the embedding API twice.
        """
        k = k or settings.retriever_top_k
        query_filter = None
        if class_id:
            query_filter = Filter(
                must=[
                    FieldCondition(
                        key="metadata.class_id",
                        match=MatchValue(value=str(class_id)),
                    )
                ]
            )
        if hasattr(self.vector_store, "similarity_search_with_score_by_vector"):
            return self.vector_store.similarity_search_with_score_by_vector(
                embedding, k=k, filter=query_filter
            )
        if hasattr(self.vector_store, "similarity_search_by_vector_with_score"):
            return self.vector_store.similarity_search_by_vector_with_score(
                embedding, k=k, filter=query_filter
            )
        raise AttributeError(
            f"Vector store {type(self.vector_store).__name__} does not implement "
            "similarity_search_with_score_by_vector or similarity_search_by_vector_with_score"
        )

    def hybrid_search_with_score(
        self,
        query: str,
        k: int | None = None,
        *,
        class_id: str | None = None,
    ) -> list[tuple[Document, float]]:
        """Run Dense + BM25 sparse hybrid search with Qdrant native RRF fusion."""
        embedding = self.embeddings.embed_query(query)
        return self.hybrid_search_by_vector_with_score(embedding, query, k=k, class_id=class_id)

    @retry(
        retry=retry_if_exception(_is_retryable_qdrant_error),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        stop=stop_after_attempt(5),
        before_sleep=lambda retry_state: logger.warning(
            "Retrying Qdrant hybrid RRF search... Attempt %s. Error: %s",
            retry_state.attempt_number,
            getattr(retry_state.outcome, "exception", lambda: None)() or "unknown error",
        ),
    )
    def hybrid_search_by_vector_with_score(
        self,
        embedding: list[float],
        query: str,
        k: int | None = None,
        *,
        class_id: str | None = None,
    ) -> list[tuple[Document, float]]:
        """Run class-scoped Dense + BM25 RRF fusion using a pre-computed dense vector."""
        k = k or settings.retriever_top_k
        sparse_query = encode_bm25_query(query)
        if not sparse_query.indices or not getattr(self, "_has_bm25", True):
            return self.similarity_search_by_vector_with_score(embedding, k=k, class_id=class_id)

        query_filter = None
        if class_id:
            query_filter = Filter(
                must=[
                    FieldCondition(
                        key="metadata.class_id",
                        match=MatchValue(value=str(class_id)),
                    )
                ]
            )
        prefetch_limit = max(k * 2, HYBRID_MIN_PREFETCH_LIMIT)
        response = self.client.query_points(
            collection_name=self.collection_name,
            prefetch=[
                Prefetch(query=embedding, using="", filter=query_filter, limit=prefetch_limit),
                Prefetch(
                    query=sparse_query,
                    using=BM25_VECTOR_NAME,
                    filter=query_filter,
                    limit=prefetch_limit,
                ),
            ],
            query=FusionQuery(fusion=Fusion.RRF),
            limit=k,
            with_payload=True,
        )
        content_key = getattr(self.vector_store, "content_payload_key", "page_content")
        metadata_key = getattr(self.vector_store, "metadata_payload_key", "metadata")
        results: list[tuple[Document, float]] = []
        for point in response.points:
            payload = point.payload or {}
            content = payload.get(content_key) or ""
            metadata = payload.get(metadata_key) or {}
            results.append(
                (
                    Document(page_content=str(content), metadata=dict(metadata)),
                    float(point.score),
                )
            )
        return results

    def as_retriever(self, **kwargs):
        """Get the underlying Qdrant vector store as a LangChain retriever.

        Args:
            **kwargs: Additional arguments to pass to the retriever (e.g., search_kwargs).

        Returns:
            VectorStoreRetriever: The LangChain retriever instance.
        """
        return self.vector_store.as_retriever(**kwargs)
