"""Tests for Gemini embedding wrapper."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from google.genai.errors import ClientError
from langchain_google_genai._common import GoogleGenerativeAIError
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config.config import settings
from app.models.gemini_key import GeminiApiKey, GeminiKeyModelCooldown
from app.models.system_config import SystemConfig
from app.services import gemini_key_service as keys
from app.services.embedding.gemini_embedding import (
    BATCH_PACING_SECONDS,
    DOCUMENT_BATCH_SIZE,
    GeminiEmbedding,
)

# ---------------------------------------------------------
# REAL API INTEGRATION TESTS
# ---------------------------------------------------------

# Skip these tests if GOOGLE_API_KEY is missing from .env
requires_api_key = pytest.mark.skipif(
    not settings.google_api_key, reason="GOOGLE_API_KEY is not set in .env"
)


@requires_api_key
def test_gemini_embedding_real_api_documents():
    """Test embedding multiple documents with the REAL Gemini API."""
    # Khởi tạo mặc định sẽ lấy key và model từ settings (config.py)
    embedder = GeminiEmbedding()

    texts = ["Hello world", "This is a real test for embedding."]
    vectors = embedder.embed_documents(texts)

    # Kiểm tra kết quả trả về có phải mảng hay không
    assert isinstance(vectors, list)
    assert len(vectors) == 2

    # Kiểm tra chiều dài vector có khớp đúng với cấu hình không
    assert len(vectors[0]) == settings.vector_size
    assert len(vectors[1]) == settings.vector_size


@requires_api_key
def test_gemini_embedding_real_api_query():
    """Test embedding a single query with the REAL Gemini API."""
    embedder = GeminiEmbedding()

    query = "What is the vector dimension?"
    vector = embedder.embed_query(query)

    assert isinstance(vector, list)
    # Kiểm tra chiều dài vector
    assert len(vector) == settings.vector_size


# ---------------------------------------------------------
# MOCK TESTS FOR EDGE CASES (Missing Key, Network Retry)
# ---------------------------------------------------------


@patch("app.services.embedding.gemini_embedding.settings")
def test_gemini_embedding_missing_api_key(mock_settings):
    """Test ValueError is raised when API key is missing."""
    mock_settings.google_api_key = None
    with pytest.raises(ValueError, match="google_api_key is required"):
        GeminiEmbedding()


@patch("app.services.embedding.gemini_embedding.GoogleGenerativeAIEmbeddings")
def test_gemini_embedding_unwraps_secret_api_key(mock_google_embeddings):
    """Pass the configured secret key to the SDK as a plain string."""
    secret_key = SecretStr("test-gemini-key")

    with patch("app.services.embedding.gemini_embedding.settings") as mock_settings:
        mock_settings.google_api_key = secret_key
        mock_settings.embedding_model = "gemini-embedding-2"
        mock_settings.vector_size = 1536

        GeminiEmbedding()

    assert mock_google_embeddings.call_args.kwargs["google_api_key"] == "test-gemini-key"


@patch("time.sleep", return_value=None)  # Skip sleep to speed up tests
@patch("app.services.embedding.gemini_embedding.GoogleGenerativeAIEmbeddings")
def test_embed_documents_retry_success(mock_google_embeddings, mock_sleep):
    """Test retry logic when API fails initially but succeeds later."""
    mock_instance = mock_google_embeddings.return_value
    # 1st call fails, 2nd call succeeds
    mock_instance.embed_documents.side_effect = [Exception("API Rate Limit"), [[0.5]]]

    embedder = GeminiEmbedding(api_key="dummy_key", model="dummy_model")
    result = embedder.embed_documents(["retry_text"])

    assert result == [[0.5]]
    # Ensure it was called exactly twice
    assert mock_instance.embed_documents.call_count == 2


@patch("time.sleep", return_value=None)
@patch("app.services.embedding.gemini_embedding.GoogleGenerativeAIEmbeddings")
def test_embed_query_retry_success(mock_google_embeddings, mock_sleep):
    """Test retry logic for a single query when API fails initially."""
    mock_instance = mock_google_embeddings.return_value
    mock_instance.embed_query.side_effect = [ConnectionError("Network error"), [0.8]]

    embedder = GeminiEmbedding(api_key="dummy_key", model="dummy_model")
    result = embedder.embed_query("search query")

    assert result == [0.8]
    assert mock_instance.embed_query.call_count == 2


@patch("time.sleep", return_value=None)
@patch("app.services.embedding.gemini_embedding.GoogleGenerativeAIEmbeddings")
def test_embed_documents_max_retries_exceeded(mock_google_embeddings, mock_sleep):
    """Test that it raises an error if it fails continuously."""
    mock_instance = mock_google_embeddings.return_value
    # Always raise an exception
    error = ConnectionError("Persistent API error")
    mock_instance.embed_documents.side_effect = error

    embedder = GeminiEmbedding(api_key="dummy_key", model="dummy_model")

    with pytest.raises(ConnectionError) as raised:
        embedder.embed_documents(["retry_text"])

    assert raised.value is error
    assert mock_instance.embed_documents.call_count == 5


@patch("time.sleep", return_value=None)
@patch("app.services.embedding.gemini_embedding.GoogleGenerativeAIEmbeddings")
def test_embed_documents_retries_minute_quota_and_succeeds(mock_google_embeddings, mock_sleep):
    """A per-minute 429 is transient: wait for the provider hint, then retry."""
    mock_instance = mock_google_embeddings.return_value
    mock_instance.embed_documents.side_effect = [
        Exception(
            "429 RESOURCE_EXHAUSTED: embed_content requests per minute limit exceeded. Please retry in 48.1s."
        ),
        [[0.5]],
    ]
    embedder = GeminiEmbedding(api_key="dummy_key", model="dummy_model")

    result = embedder.embed_documents(["lesson"])

    assert result == [[0.5]]
    assert mock_instance.embed_documents.call_count == 2
    assert mock_sleep.call_args_list[0].args[0] >= 48


@patch("time.sleep", return_value=None)
@patch("app.services.embedding.gemini_embedding.GoogleGenerativeAIEmbeddings")
def test_embed_documents_empty_list(mock_google_embeddings, mock_sleep):
    """Test behavior when passing an empty list of documents."""
    mock_instance = mock_google_embeddings.return_value
    mock_instance.embed_documents.return_value = []

    embedder = GeminiEmbedding(api_key="dummy_key", model="dummy_model")
    result = embedder.embed_documents([])

    assert result == []
    mock_instance.embed_documents.assert_called_once_with([], batch_size=DOCUMENT_BATCH_SIZE)


@patch("time.sleep", return_value=None)
@patch("app.services.embedding.gemini_embedding.GoogleGenerativeAIEmbeddings")
def test_embed_documents_paces_batches_under_the_minute_limit(mock_google_embeddings, mock_sleep):
    """Large uploads must stay under the free-tier requests-per-minute window."""
    mock_instance = mock_google_embeddings.return_value
    mock_instance.embed_documents.side_effect = lambda texts, batch_size: [[0.1]] * len(texts)

    embedder = GeminiEmbedding(api_key="dummy_key", model="dummy_model")
    vectors = embedder.embed_documents([f"chunk-{index}" for index in range(100)])

    assert len(vectors) == 100
    batch_sizes = [len(call.args[0]) for call in mock_instance.embed_documents.call_args_list]
    assert batch_sizes == [45, 45, 10]
    assert [call.args[0] for call in mock_sleep.call_args_list] == [BATCH_PACING_SECONDS] * 2


@pytest.fixture
def pool(monkeypatch):
    monkeypatch.setattr(settings, "google_api_key", None)
    monkeypatch.setattr(settings, "embedding_model", "gemini-embedding-2")
    monkeypatch.setattr(keys, "list_models", lambda _: ["models/gemini-embedding-2"])
    with create_engine("sqlite://").connect() as conn, Session(conn, expire_on_commit=False) as db:
        GeminiApiKey.__table__.create(conn)
        GeminiKeyModelCooldown.__table__.create(conn)
        SystemConfig.__table__.create(conn)
        yield db


@pytest.fixture
def provider():
    clients = defaultdict(Mock)
    with (
        patch(
            "app.services.embedding.gemini_embedding.GoogleGenerativeAIEmbeddings",
            side_effect=lambda *, google_api_key, **_: clients[google_api_key],
        ),
        patch("time.sleep") as sleep,
    ):
        yield clients, sleep


@pytest.fixture
def daily_quota_error():
    description = (
        "Embed content requests per day limit exceeded on Free Tier. "
        "See https://aistudio.google.com/docs/rate-limits."
    )
    response = {
        "error": {
            "code": 429,
            "message": (
                "You exceeded your current quota, please check your plan and billing details. "
                "For more information on this error, head to: "
                "https://aistudio.google.com/docs/rate-limits. To monitor your current usage, "
                "head to: https://ai.dev/rate-limit. \n* Quota exceeded for metric: "
                "generativelanguage.googleapis.com/embed_content_free_tier_requests, "
                f"limit: 1000, model: gemini-embedding-2, description: {description}"
                "\nPlease retry in 6h33m58.532461875s."
            ),
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.Help",
                    "links": [
                        {
                            "description": "Learn more about Gemini API quotas",
                            "url": "https://aistudio.google.com/docs/rate-limits",
                        }
                    ],
                },
                {
                    "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                    "violations": [
                        {
                            "description": description,
                            "quotaMetric": (
                                "generativelanguage.googleapis.com/embed_content_free_tier_requests"
                            ),
                            "quotaId": "EmbedContentRequestsPerDayPerProjectPerModel-FreeTier",
                            "quotaDimensions": {"model": "gemini-embedding-2", "location": "global"},
                            "quotaValue": "1000",
                        }
                    ],
                },
                {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "23638s"},
            ],
        }
    }
    cause = ClientError(429, response)
    error = GoogleGenerativeAIError(f"Error embedding content ({cause.status}): {cause}")
    error.__cause__ = cause
    return error


def test_daily_quota_rotates_the_failed_batch_and_preserves_vector_order(
    pool, provider, daily_quota_error
):
    clients, sleep = provider
    keys.create_key(pool, name="First", api_key="key-a", priority=1)
    keys.create_key(pool, name="Backup", api_key="key-b", priority=2)
    first = [[float(i)] for i in range(45)]
    second = [[float(i)] for i in range(45, 90)]
    texts = [str(i) for i in range(91)]
    clients["key-a"].embed_documents.side_effect = [first, daily_quota_error]
    clients["key-b"].embed_documents.side_effect = [second, [[90.0]]]

    assert GeminiEmbedding(db=pool).embed_documents(texts) == first + second + [[90.0]]
    assert [call.args[0] for call in clients["key-a"].embed_documents.call_args_list] == [
        texts[:45], texts[45:90]
    ]
    assert [call.args[0] for call in clients["key-b"].embed_documents.call_args_list] == [
        texts[45:90], texts[90:]
    ]
    assert [call.args[0] for call in sleep.call_args_list] == [30.0, 30.0]


def test_daily_quota_rotates_the_same_query_and_reselects_at_midnight(
    pool, provider, daily_quota_error, monkeypatch
):
    clients, sleep = provider
    reset = datetime(2026, 11, 27, 8, tzinfo=UTC)
    now = datetime(2026, 11, 26, 23, 30, tzinfo=UTC)
    monkeypatch.setattr(keys, "_now", lambda value=None: value or now)
    first = keys.create_key(pool, name="First", api_key="key-a", priority=1)
    keys.create_key(pool, name="Backup", api_key="key-b", priority=2)
    clients["key-a"].embed_query.side_effect = [daily_quota_error, [1.0]]
    clients["key-b"].embed_query.return_value = [2.0]
    embedder = GeminiEmbedding(db=pool)

    assert embedder.embed_query("same query") == [2.0]
    assert first.cooldown_until is None
    assert first.model_cooldowns[0].model_id == "gemini-embedding-2"
    assert first.model_cooldowns[0].limit_type == "daily_quota"
    assert first.model_cooldowns[0].cooldown_until.replace(tzinfo=UTC) == reset
    clients["key-a"].embed_query.assert_called_once_with("same query")
    clients["key-b"].embed_query.assert_called_once_with("same query")

    now = reset - timedelta(microseconds=1)
    assert embedder.embed_query("before reset") == [2.0]
    now = reset
    assert embedder.embed_query("at reset") == [1.0]
    sleep.assert_not_called()


@pytest.mark.parametrize("query", [False, True])
def test_auto_switch_tries_distinct_environment_key_after_pool(
    pool, provider, daily_quota_error, monkeypatch, query
):
    clients, sleep = provider
    keys.create_key(pool, name="First", api_key="key-a", priority=1)
    keys.create_key(pool, name="Second", api_key="key-b", priority=2)
    monkeypatch.setattr(settings, "google_api_key", SecretStr(" env-key "))
    embedder = GeminiEmbedding(db=pool)
    if query:
        clients["key-a"].embed_query.side_effect = daily_quota_error
        clients["key-b"].embed_query.side_effect = daily_quota_error
        clients["env-key"].embed_query.return_value = [3.0]
        assert embedder.embed_query("lesson") == [3.0]
        for key in ("key-a", "key-b", "env-key"):
            clients[key].embed_query.assert_called_once_with("lesson")
    else:
        clients["key-a"].embed_documents.side_effect = daily_quota_error
        clients["key-b"].embed_documents.side_effect = daily_quota_error
        clients["env-key"].embed_documents.return_value = [[3.0]]
        assert embedder.embed_documents(["lesson"]) == [[3.0]]
        for key in ("key-a", "key-b", "env-key"):
            clients[key].embed_documents.assert_called_once_with(["lesson"], batch_size=45)
    sleep.assert_not_called()


@pytest.mark.parametrize("status", [keys.STATUS_PAUSED, keys.STATUS_INVALID, keys.STATUS_COOLDOWN])
def test_environment_key_cannot_bypass_pool_status(pool, provider, monkeypatch, status):
    clients, _ = provider
    key = keys.create_key(pool, name="Registered", api_key="env-key")
    monkeypatch.setattr(settings, "google_api_key", SecretStr(" env-key "))
    if status == keys.STATUS_COOLDOWN:
        keys.mark_key_failure(pool, key, "429 RESOURCE_EXHAUSTED")
    else:
        keys.set_status(pool, key, status)

    with pytest.raises(keys.GeminiKeyError, match="currently unavailable or in cooldown"):
        GeminiEmbedding(db=pool).embed_query("lesson")

    assert not clients


def test_exhausted_pool_surfaces_original_daily_quota_error(pool, provider, daily_quota_error):
    clients, sleep = provider
    keys.create_key(pool, name="First", api_key="key-a")
    clients["key-a"].embed_documents.side_effect = daily_quota_error

    with pytest.raises(GoogleGenerativeAIError) as raised:
        GeminiEmbedding(db=pool).embed_documents(["lesson"])

    assert raised.value is daily_quota_error
    clients["key-a"].embed_documents.assert_called_once()
    sleep.assert_not_called()


def test_unreadable_pool_entry_does_not_block_failover(pool, provider, daily_quota_error):
    clients, _ = provider
    keys.create_key(pool, name="First", api_key="key-a", priority=1)
    unreadable = keys.create_key(pool, name="Unreadable", api_key="key-b", priority=2)
    keys.create_key(pool, name="Backup", api_key="key-c", priority=3)
    unreadable.encrypted_key = "unreadable ciphertext"
    pool.commit()
    clients["key-a"].embed_query.side_effect = daily_quota_error
    clients["key-c"].embed_query.return_value = [3.0]

    assert GeminiEmbedding(db=pool).embed_query("lesson") == [3.0]
    assert set(clients) == {"key-a", "key-c"}


def test_provider_request_timeout_rotates_without_wait(pool, provider):
    clients, sleep = provider
    keys.create_key(pool, name="First", api_key="key-a", priority=1)
    keys.create_key(pool, name="Backup", api_key="key-b", priority=2)
    clients["key-a"].embed_query.side_effect = ClientError(408, {"message": "Request Timeout"})
    clients["key-b"].embed_query.return_value = [2.0]

    assert GeminiEmbedding(db=pool).embed_query("lesson") == [2.0]
    sleep.assert_not_called()


def test_auto_switch_off_retries_only_initial_key_for_transient_error(pool, provider):
    clients, sleep = provider
    keys.create_key(pool, name="First", api_key="key-a", priority=1)
    keys.create_key(pool, name="Backup", api_key="key-b", priority=2)
    keys.set_auto_switch(pool, False)
    clients["key-a"].embed_documents.side_effect = [
        RuntimeError("429 RESOURCE_EXHAUSTED. {'retryDelay': '37.25s'}"), [[1.0]]
    ]

    assert GeminiEmbedding(db=pool).embed_documents(["lesson"]) == [[1.0]]
    assert clients["key-a"].embed_documents.call_count == 2
    assert set(clients) == {"key-a"}
    sleep.assert_called_once_with(38.25)


@pytest.mark.parametrize("explicit", [False, True])
def test_daily_quota_stops_without_using_another_credential(
    pool, provider, daily_quota_error, explicit
):
    clients, sleep = provider
    first = keys.create_key(pool, name="First", api_key="key-a", priority=1)
    keys.create_key(pool, name="Backup", api_key="key-b", priority=2)
    keys.set_auto_switch(pool, explicit)
    clients["key-a"].embed_query.side_effect = daily_quota_error

    with pytest.raises(GoogleGenerativeAIError) as raised:
        GeminiEmbedding(db=pool, api_key=SecretStr("key-a") if explicit else None).embed_query(
            "lesson"
        )

    assert raised.value is daily_quota_error
    clients["key-a"].embed_query.assert_called_once()
    assert set(clients) == {"key-a"}
    assert (not first.model_cooldowns) == explicit
    sleep.assert_not_called()


@pytest.mark.parametrize("query,pool_size", [(False, 6), (True, 6)])
def test_auto_switch_tries_all_pool_keys(
    pool, provider, daily_quota_error, query, pool_size
):
    clients, sleep = provider
    for priority in range(pool_size):
        raw_key = f"key-{priority}"
        keys.create_key(pool, name=raw_key, api_key=raw_key, priority=priority)
        client = clients[raw_key]
        client.embed_query.side_effect = daily_quota_error
        client.embed_documents.side_effect = daily_quota_error

    embedder = GeminiEmbedding(db=pool)
    with pytest.raises(GoogleGenerativeAIError) as raised:
        if query:
            embedder.embed_query("lesson")
        else:
            embedder.embed_documents(["lesson"])

    assert raised.value is daily_quota_error
    assert [len(client.method_calls) for client in clients.values()] == [1] * pool_size
    sleep.assert_not_called()


@pytest.mark.parametrize("message", ["401 Unauthorized", "400 INVALID_ARGUMENT: API_KEY_INVALID"])
def test_authentication_error_rotates_and_invalidates_only_failed_key(pool, provider, message):
    clients, sleep = provider
    first = keys.create_key(pool, name="First", api_key="key-a", priority=1)
    backup = keys.create_key(pool, name="Backup", api_key="key-b", priority=2)
    clients["key-a"].embed_query.side_effect = RuntimeError(message)
    clients["key-b"].embed_query.return_value = [2.0]

    assert GeminiEmbedding(db=pool).embed_query("lesson") == [2.0]
    assert first.status == keys.STATUS_INVALID
    assert backup.status == keys.STATUS_ACTIVE
    sleep.assert_not_called()


def test_invalid_request_keeps_the_key_active_and_does_not_retry(pool, provider):
    clients, sleep = provider
    first = keys.create_key(pool, name="First", api_key="key-a", priority=1)
    keys.create_key(pool, name="Backup", api_key="key-b", priority=2)
    error = RuntimeError("400 INVALID_ARGUMENT: Invalid input data")
    clients["key-a"].embed_documents.side_effect = error

    with pytest.raises(RuntimeError) as raised:
        GeminiEmbedding(db=pool).embed_documents(["lesson"])

    assert raised.value is error
    assert (first.status, first.cooldown_until, first.last_error) == (keys.STATUS_ACTIVE, None, "")
    assert set(clients) == {"key-a"}
    clients["key-a"].embed_documents.assert_called_once()
    sleep.assert_not_called()


def test_pool_minute_quota_cools_failed_key_without_delaying_rotation(pool, provider, monkeypatch):
    clients, sleep = provider
    now = datetime(2026, 11, 26, 23, 30, tzinfo=UTC)
    monkeypatch.setattr(keys, "_now", lambda value=None: value or now)
    first = keys.create_key(pool, name="First", api_key="key-a", priority=1)
    keys.create_key(pool, name="Backup", api_key="key-b", priority=2)
    clients["key-a"].embed_documents.side_effect = RuntimeError(
        "429 RESOURCE_EXHAUSTED: You exceeded your current quota. "
        "Embed content requests per minute limit exceeded. {'retryDelay': '19.5s'}"
    )
    clients["key-b"].embed_documents.return_value = [[2.0]]

    assert GeminiEmbedding(db=pool).embed_documents(["lesson"]) == [[2.0]]
    assert first.cooldown_until is None
    assert first.model_cooldowns[0].model_id == "gemini-embedding-2"
    assert first.model_cooldowns[0].limit_type == "rate_limit"
    assert first.model_cooldowns[0].cooldown_until.replace(tzinfo=UTC) == now + timedelta(seconds=19.5)
    sleep.assert_not_called()


def test_auto_switch_does_not_retry_same_minute_limited_environment_key(pool, provider, monkeypatch):
    clients, sleep = provider
    monkeypatch.setattr(settings, "google_api_key", "env-key")
    error = RuntimeError("429 RESOURCE_EXHAUSTED: requests per minute limit exceeded")
    clients["env-key"].embed_documents.side_effect = error

    with pytest.raises(RuntimeError) as raised:
        GeminiEmbedding(db=pool).embed_documents(["lesson"])

    assert raised.value is error
    clients["env-key"].embed_documents.assert_called_once()
    sleep.assert_not_called()


def test_provider_sub_batch_failure_does_not_resend_successful_sub_batch(pool, daily_quota_error):
    keys.create_key(pool, name="First", api_key="key-a", priority=1)
    keys.create_key(pool, name="Backup", api_key="key-b", priority=2)
    # The SDK's token ceiling splits these two long texts inside a single group of 45.
    texts = ["a, " * 2000, "b, " * 2000]
    first = Mock()
    backup = Mock()
    first.models.embed_content.side_effect = [
        SimpleNamespace(embeddings=[SimpleNamespace(values=[1.0])]),
        daily_quota_error.__cause__,
    ]
    backup.models.embed_content.return_value = SimpleNamespace(
        embeddings=[SimpleNamespace(values=[2.0])]
    )

    with patch(
        "langchain_google_genai.embeddings.Client",
        side_effect=lambda *, api_key, **_: {"key-a": first, "key-b": backup}[api_key],
    ):
        assert GeminiEmbedding(db=pool).embed_documents(texts) == [[1.0], [2.0]]

    assert [call.kwargs["contents"] for call in first.models.embed_content.call_args_list] == [
        [{"parts": [{"text": text}]}] for text in texts
    ]
    assert backup.models.embed_content.call_count == 1
    assert backup.models.embed_content.call_args.kwargs["contents"] == [
        {"parts": [{"text": texts[1]}]}
    ]


def test_all_pool_keys_in_cooldown_raises_clear_error_instead_of_missing_key(
    pool, daily_quota_error, monkeypatch
):
    monkeypatch.setattr(settings, "google_api_key", "key-a")
    key = keys.create_key(pool, name="First", api_key="key-a", priority=1)
    keys.mark_key_failure(pool, key, daily_quota_error, model="gemini-embedding-2")

    with pytest.raises(keys.GeminiKeyError, match="currently unavailable or in cooldown"):
        GeminiEmbedding(db=pool).embed_query("question")
