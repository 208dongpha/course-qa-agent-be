"""Tests for Qdrant store wrapper."""

from contextlib import closing
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_google_genai._common import GoogleGenerativeAIError

from app.config import settings
from app.services.vector_store.qdrant_store import QdrantStore, delete_points_by_document_id


@patch("app.services.vector_store.qdrant_store.QdrantVectorStore")
@patch("app.services.vector_store.qdrant_store.QdrantClient")
def test_qdrant_store_initialization(mock_qdrant_client, mock_qdrant_vector_store):
    """Test QdrantStore correctly initializes and creates collection if missing."""
    mock_client_instance = mock_qdrant_client.return_value
    mock_client_instance.collection_exists.return_value = False

    mock_embeddings = MagicMock()

    QdrantStore(
        embeddings=mock_embeddings,
        url="http://test:6333",
        collection_name="test_col",
        api_key="test_key",
        vector_size=128,
    )

    # Check client init
    mock_qdrant_client.assert_called_once_with(url="http://test:6333", api_key="test_key")

    # Check collection creation
    mock_client_instance.collection_exists.assert_called_once_with("test_col")
    mock_client_instance.create_collection.assert_called_once()

    # Check VectorStore wrapper init
    mock_qdrant_vector_store.assert_called_once_with(
        client=mock_client_instance, collection_name="test_col", embedding=mock_embeddings,
        validate_collection_config=False,
    )


@pytest.mark.parametrize("operation", ["add_documents", "similarity_search", "similarity_search_with_score"])
def test_qdrant_does_not_retry_gemini_provider_errors(operation):
    error = GoogleGenerativeAIError("Error embedding content (INVALID_ARGUMENT): 400 bad input")
    embeddings = MagicMock(spec=Embeddings)
    embeddings.embed_documents.side_effect = error
    embeddings.embed_query.side_effect = error
    with (
        patch("app.services.vector_store.qdrant_store.QdrantClient") as qdrant,
        patch("app.services.vector_store.qdrant_store.QdrantVectorStore"),
        patch("time.sleep") as sleep,
    ):
        store = QdrantStore(embeddings=embeddings, url="dummy", collection_name="dummy")
        args = [Document(page_content="lesson")] if operation == "add_documents" else "lesson"

        with pytest.raises(GoogleGenerativeAIError) as raised:
            getattr(store, operation)(args)

    assert raised.value is error
    assert len(embeddings.method_calls) == 1
    qdrant.return_value.upsert.assert_not_called()
    sleep.assert_not_called()


@patch("time.sleep", return_value=None)
@patch("app.services.vector_store.qdrant_store.QdrantVectorStore")
@patch("app.services.vector_store.qdrant_store.QdrantClient")
def test_qdrant_store_similarity_search_retry(
    mock_qdrant_client, mock_qdrant_vector_store, mock_sleep
):
    """Qdrant retries must reuse the vector from the first embedding call."""
    search = mock_qdrant_vector_store.return_value.similarity_search_with_score_by_vector
    doc_result = Document(page_content="result")
    search.side_effect = [Exception("Timeout"), [(doc_result, 0.9)]]

    embeddings = MagicMock(spec=Embeddings)
    embeddings.embed_query.return_value = [0.1]
    store = QdrantStore(embeddings=embeddings, url="dummy", collection_name="dummy")

    assert store.similarity_search("query", k=1) == [doc_result]
    embeddings.embed_query.assert_called_once_with("query")
    assert [call.args[0] for call in search.call_args_list] == [[0.1], [0.1]]


@patch("app.services.vector_store.qdrant_store.QdrantVectorStore")
@patch("app.services.vector_store.qdrant_store.QdrantClient")
def test_qdrant_store_collection_exists(mock_qdrant_client, mock_qdrant_vector_store):
    """Test initialization when collection already exists (should not create it)."""
    mock_client_instance = mock_qdrant_client.return_value
    mock_client_instance.collection_exists.return_value = True

    QdrantStore(embeddings=MagicMock(), url="dummy", collection_name="existing_col")

    # Should check if collection exists
    mock_client_instance.collection_exists.assert_called_once_with("existing_col")
    # Should NOT attempt to create the collection
    mock_client_instance.create_collection.assert_not_called()


@patch("time.sleep", return_value=None)
@patch("app.services.vector_store.qdrant_store.QdrantVectorStore")
@patch("app.services.vector_store.qdrant_store.QdrantClient")
def test_qdrant_store_add_documents_max_retries_exceeded(
    mock_qdrant_client, mock_qdrant_vector_store, mock_sleep
):
    """Test add_documents raises RetryError if it fails continuously."""
    mock_client_instance = mock_qdrant_client.return_value
    mock_client_instance.collection_exists.return_value = True

    mock_vector_store_instance = mock_qdrant_vector_store.return_value
    mock_vector_store_instance.content_payload_key = "page_content"
    mock_vector_store_instance.metadata_payload_key = "metadata"
    mock_client_instance.upsert.side_effect = Exception("Persistent DB Error")

    embeddings = MagicMock(spec=Embeddings)
    embeddings.embed_documents.return_value = [[0.1]]
    store = QdrantStore(embeddings=embeddings, url="dummy", collection_name="dummy")

    from tenacity import RetryError

    with pytest.raises(RetryError):
        store.add_documents([Document(page_content="test")])

    assert mock_client_instance.upsert.call_count == 5
    embeddings.embed_documents.assert_called_once_with(["test"])


@patch("app.services.vector_store.qdrant_store.QdrantVectorStore")
@patch("app.services.vector_store.qdrant_store.QdrantClient")
def test_qdrant_store_as_retriever(mock_qdrant_client, mock_qdrant_vector_store):
    """Test getting the retriever from the store correctly applies arguments."""
    mock_client_instance = mock_qdrant_client.return_value
    mock_client_instance.collection_exists.return_value = True

    mock_vector_store_instance = mock_qdrant_vector_store.return_value
    mock_retriever = MagicMock()
    mock_vector_store_instance.as_retriever.return_value = mock_retriever

    store = QdrantStore(embeddings=MagicMock(), url="dummy", collection_name="dummy")

    retriever = store.as_retriever(search_kwargs={"k": 5})

    # Should call internal as_retriever with right arguments and return it
    mock_vector_store_instance.as_retriever.assert_called_once_with(search_kwargs={"k": 5})
    assert retriever == mock_retriever


def test_delete_points_by_document_id_purges_matching_chunks():
    """AI-39 (AC-01): one filter deletes every chunk of the file."""
    client = MagicMock()
    client.collection_exists.return_value = True
    client.count.return_value = MagicMock(count=3)

    removed = delete_points_by_document_id(
        "doc-1",
        url="http://test:6333",
        collection_name="test_col",
        client=client,
    )

    assert removed == 3
    assert client.count.call_args.kwargs["collection_name"] == "test_col"
    selector = client.delete.call_args.kwargs["points_selector"]
    assert selector.must[0].key == "metadata.document_id"
    assert selector.must[0].match.value == "doc-1"
    assert client.delete.call_args.kwargs["wait"] is True


def test_delete_points_by_document_id_skips_missing_collection():
    """Nothing was ever indexed: report 0 without touching the server."""
    client = MagicMock()
    client.collection_exists.return_value = False

    removed = delete_points_by_document_id(
        "doc-1",
        url="http://test:6333",
        collection_name="test_col",
        client=client,
    )

    assert removed == 0
    client.delete.assert_not_called()


def test_delete_points_by_document_id_against_real_qdrant_semantics():
    """AI-39 (AC-01): the payload filter removes exactly one file's points.

    Runs against qdrant-client's in-memory server implementation, so the
    Filter/MatchValue payload selector is exercised for real (no Docker).
    """
    from qdrant_client import QdrantClient
    from qdrant_client.http.models import Distance, PointStruct, VectorParams

    client = QdrantClient(":memory:")
    client.create_collection(
        collection_name="test_col",
        vectors_config=VectorParams(size=2, distance=Distance.COSINE),
    )
    client.upsert(
        collection_name="test_col",
        points=[
            PointStruct(
                id=1,
                vector=[0.1, 0.2],
                payload={"metadata": {"document_id": "doc-1"}},
            ),
            PointStruct(
                id=2,
                vector=[0.3, 0.4],
                payload={"metadata": {"document_id": "doc-1"}},
            ),
            PointStruct(
                id=3,
                vector=[0.5, 0.6],
                payload={"metadata": {"document_id": "doc-2"}},
            ),
        ],
    )

    removed = delete_points_by_document_id(
        "doc-1",
        url="http://unused",
        collection_name="test_col",
        client=client,
    )

    assert removed == 2
    # Only the other document's chunk survives (AC-02: no answers from doc-1).
    remaining = client.count(collection_name="test_col", exact=True).count
    assert remaining == 1
    assert [p.payload["metadata"]["document_id"] for p in client.scroll("test_col")[0]] == ["doc-2"]


@patch("app.services.vector_store.qdrant_store.QdrantVectorStore")
@patch("app.services.vector_store.qdrant_store.QdrantClient")
def test_similarity_search_with_score_forwards_class_filter(
    mock_qdrant_client, mock_qdrant_vector_store
):
    """AI-65 (AC-01): scored retrieval is filtered to the caller's class."""

    mock_client_instance = mock_qdrant_client.return_value
    mock_client_instance.collection_exists.return_value = True
    mock_vector_store_instance = mock_qdrant_vector_store.return_value
    expected = [(Document(page_content="chunk"), 0.87)]
    mock_vector_store_instance.similarity_search_with_score_by_vector.return_value = expected

    embeddings = MagicMock(spec=Embeddings)
    embeddings.embed_query.return_value = [0.1]
    store = QdrantStore(embeddings=embeddings, url="dummy", collection_name="dummy")
    result = store.similarity_search_with_score("question", k=5, class_id="class-1")

    assert result == expected
    kwargs = mock_vector_store_instance.similarity_search_with_score_by_vector.call_args.kwargs
    assert kwargs["k"] == 5
    selector = kwargs["filter"]
    assert selector.must[0].key == "metadata.class_id"
    assert selector.must[0].match.value == "class-1"


@patch("app.services.vector_store.qdrant_store.QdrantVectorStore")
@patch("app.services.vector_store.qdrant_store.QdrantClient")
def test_similarity_search_with_score_without_class_has_no_filter(
    mock_qdrant_client, mock_qdrant_vector_store
):
    """Admin-wide retrieval may omit the class filter; chunks still carry metadata."""

    mock_client_instance = mock_qdrant_client.return_value
    mock_client_instance.collection_exists.return_value = True
    mock_vector_store_instance = mock_qdrant_vector_store.return_value
    mock_vector_store_instance.similarity_search_with_score_by_vector.return_value = []

    embeddings = MagicMock(spec=Embeddings)
    embeddings.embed_query.return_value = [0.1]
    store = QdrantStore(embeddings=embeddings, url="dummy", collection_name="dummy")
    store.similarity_search_with_score("question")

    kwargs = mock_vector_store_instance.similarity_search_with_score_by_vector.call_args.kwargs
    assert kwargs["filter"] is None
    assert kwargs["k"] == settings.retriever_top_k


@patch("app.services.vector_store.qdrant_store.QdrantVectorStore")
@patch("app.services.vector_store.qdrant_store.QdrantClient")
def test_add_documents_with_embedding_texts_stores_clean_content(
    mock_qdrant_client, mock_qdrant_vector_store
):
    """Contextual text is embedded while the payload keeps the clean page_content."""
    mock_client_instance = mock_qdrant_client.return_value
    mock_client_instance.collection_exists.return_value = True
    mock_vector_store_instance = mock_qdrant_vector_store.return_value
    mock_vector_store_instance.content_payload_key = "page_content"
    mock_vector_store_instance.metadata_payload_key = "metadata"

    embeddings = MagicMock()
    embeddings.embed_documents.return_value = [[0.1, 0.2], [0.3, 0.4]]
    store = QdrantStore(embeddings=embeddings, url="dummy", collection_name="dummy")
    docs = [
        Document(page_content="clean one", metadata={"document_id": "doc-1"}),
        Document(page_content="clean two", metadata={"document_id": "doc-1"}),
    ]
    embedding_texts = ["File: lesson.pdf\nclean one", "File: lesson.pdf\nclean two"]

    point_ids = store.add_documents(docs, embedding_texts=embedding_texts)

    embeddings.embed_documents.assert_called_once_with(embedding_texts)
    mock_vector_store_instance.add_documents.assert_not_called()
    assert len(point_ids) == 2

    points = mock_client_instance.upsert.call_args.kwargs["points"]
    assert [p.payload["page_content"] for p in points] == ["clean one", "clean two"]
    assert [p.payload["metadata"] for p in points] == [
        {"document_id": "doc-1"},
        {"document_id": "doc-1"},
    ]


def test_add_documents_rejects_mismatched_embedding_texts():
    """A caller bug must fail loudly instead of silently embedding page_content."""
    store = QdrantStore.__new__(QdrantStore)

    with pytest.raises(ValueError, match="embedding_texts"):
        store.add_documents(
            [Document(page_content="one"), Document(page_content="two")],
            embedding_texts=["only one"],
        )


@patch("app.services.vector_store.qdrant_store.QdrantVectorStore")
@patch("app.services.vector_store.qdrant_store.QdrantClient")
def test_add_documents_batches_upsert(mock_qdrant_client, mock_qdrant_vector_store):
    """Large uploads are split so one Qdrant request cannot grow without bound."""
    mock_client_instance = mock_qdrant_client.return_value
    mock_client_instance.collection_exists.return_value = True
    mock_vector_store_instance = mock_qdrant_vector_store.return_value
    mock_vector_store_instance.content_payload_key = "page_content"
    mock_vector_store_instance.metadata_payload_key = "metadata"

    embeddings = MagicMock()
    embeddings.embed_documents.return_value = [[0.1]] * 70
    store = QdrantStore(embeddings=embeddings, url="dummy", collection_name="dummy")
    docs = [Document(page_content=f"chunk {i}") for i in range(70)]

    point_ids = store.add_documents(docs, embedding_texts=[doc.page_content for doc in docs])

    assert len(point_ids) == 70
    embeddings.embed_documents.assert_called_once()
    assert len(embeddings.embed_documents.call_args.args[0]) == 70
    assert [len(call.kwargs["points"]) for call in mock_client_instance.upsert.call_args_list] == [
        64,
        6,
    ]


@patch("time.sleep", return_value=None)
@patch("app.services.vector_store.qdrant_store.QdrantVectorStore")
@patch("app.services.vector_store.qdrant_store.QdrantClient")
@pytest.mark.parametrize("contextual_texts", [None, ["File: lesson.pdf\nclean"]])
def test_add_documents_retries_only_upsert(
    mock_qdrant_client, mock_qdrant_vector_store, mock_sleep, contextual_texts
):
    """A transient Qdrant failure must not re-run the embedding calls."""
    mock_client_instance = mock_qdrant_client.return_value
    mock_client_instance.collection_exists.return_value = True
    mock_client_instance.upsert.side_effect = [Exception("Network Error"), None]
    mock_vector_store_instance = mock_qdrant_vector_store.return_value
    mock_vector_store_instance.content_payload_key = "page_content"
    mock_vector_store_instance.metadata_payload_key = "metadata"

    embeddings = MagicMock()
    embeddings.embed_documents.return_value = [[0.1]]
    store = QdrantStore(embeddings=embeddings, url="dummy", collection_name="dummy")

    store.add_documents(
        [Document(page_content="clean")],
        embedding_texts=contextual_texts,
    )

    assert embeddings.embed_documents.call_count == 1
    assert mock_client_instance.upsert.call_count == 2


def test_qdrant_validation_uses_configured_vector_size_without_embedding():
    from qdrant_client import QdrantClient

    embeddings = MagicMock(spec=Embeddings)
    with closing(QdrantClient(":memory:")) as client, patch(
        "app.services.vector_store.qdrant_store.QdrantClient", return_value=client
    ):
        QdrantStore(embeddings=embeddings, url="dummy", collection_name="demo", vector_size=2)

    embeddings.embed_documents.assert_not_called()
