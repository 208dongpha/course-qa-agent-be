"""Gemini embedding service."""

import logging
import time
from collections.abc import Callable
from uuid import UUID

from langchain_core.embeddings import Embeddings
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from pydantic import SecretStr
from sqlalchemy.orm import Session

from app.config.config import settings
from app.services import gemini_key_service
from app.services.gemini_key_service import GeminiKeyError, ResolvedGeminiKey

logger = logging.getLogger(__name__)

# Free-tier Gemini counting: every text in a batch counts as one request against
# a 100-requests-per-minute window. Pace document batches so a single upload can
# never exhaust that window: 45 texts every 30s keeps the rolling minute at 90.
DOCUMENT_BATCH_SIZE = 45
BATCH_PACING_SECONDS = 30.0
MAX_RETRY_DELAY_SECONDS = 65.0

# Use the SDK's token ceiling before retrying individual provider requests.
_prepare_provider_batches = GoogleGenerativeAIEmbeddings._prepare_batches


class GeminiEmbedding(Embeddings):
    """Wrapper for Google Gemini Embedding API with retry and key rotation."""

    # Minimum attempts even without pool (for transient retry on a fixed key).
    _MIN_QUERY_ATTEMPTS = 3
    _MIN_BATCH_ATTEMPTS = 5

    def __init__(
        self,
        api_key: str | SecretStr | None = None,
        model: str | None = None,
        db: Session | None = None,
    ) -> None:
        """Initialize the Gemini embedding wrapper.

        Args:
            api_key (str | SecretStr | None): Explicit key for tests/DI.
            model (str | None): The embedding model to use.
            db (Session | None): Session used to select a key from the admin pool.
        """
        self._db = db
        self._model = model or settings.embedding_model
        self._api_key: str | None = None
        self._auto_switch = (
            api_key is None and db is not None and gemini_key_service.get_auto_switch(db)
        )
        self._pool_size = (
            gemini_key_service.active_key_count(db) if db is not None else 0
        )
        self._fixed_key: ResolvedGeminiKey | None = None
        if not self._auto_switch:
            if api_key is None and db is not None:
                self._fixed_key = self._resolve_key(set())
            else:
                credential = settings.google_api_key if api_key is None else api_key
                raw = (
                    credential.get_secret_value() if isinstance(credential, SecretStr) else credential
                )
                if raw:
                    self._fixed_key = ResolvedGeminiKey(raw, None, "Standalone")
            if self._fixed_key is None:
                raise self._missing_key_error()
            self._build_client(self._fixed_key.api_key)

    def _missing_key_error(self) -> ValueError:
        if self._db is not None and gemini_key_service.has_configured_keys(self._db):
            return GeminiKeyError(
                f"All Gemini API keys are currently unavailable or in cooldown for model '{self._model}'."
            )
        return ValueError("google_api_key is required for GeminiEmbedding.")

    def _build_client(self, api_key: str) -> None:
        self._embeddings = GoogleGenerativeAIEmbeddings(
            model=self._model,
            google_api_key=api_key,  # type: ignore
            output_dimensionality=settings.vector_size,
        )
        self._api_key = api_key

    def _resolve_key(self, exclude_ids: set[UUID]) -> ResolvedGeminiKey | None:
        assert self._db is not None
        return gemini_key_service.resolve_key(
            self._db,
            model=self._model,
            exclude_ids=exclude_ids,
            exclude_registered_env=True,
            skip_undecryptable=True,
        )

    def _embed[Result](
        self,
        operation: Callable[[GoogleGenerativeAIEmbeddings], Result],
        *,
        attempts: int,
        wait: bool = False,
    ) -> Result:
        excluded: set[UUID] = set()
        key = self._fixed_key or self._resolve_key(excluded)
        if key is None:
            raise self._missing_key_error()

        for attempt in range(1, attempts + 1):
            if self._api_key != key.api_key:
                self._build_client(key.api_key)
            try:
                result = operation(self._embeddings)
            except Exception as error:
                kind = gemini_key_service.classify_key_failure(error)
                if kind in {"request", "unknown"}:
                    raise
                if self._db is not None and key.key is not None:
                    gemini_key_service.mark_key_failure(
                        self._db, key.key, error, model=self._model
                    )
                if attempt == attempts:
                    raise

                if self._auto_switch:
                    if key.key_id is None:
                        raise  # The environment credential is the final fallback.
                    excluded.add(key.key_id)
                    next_key = self._resolve_key(excluded)
                    if next_key is None:
                        raise
                    logger.warning(
                        "Gemini embedding switched key for model=%s from %s to %s after %s.",
                        self._model,
                        key.key_id,
                        next_key.key_id or "environment",
                        kind,
                    )
                    key = next_key
                elif kind != "transient":
                    raise
                elif wait:
                    hint = gemini_key_service.retry_delay_seconds(error)
                    delay = min(2 ** (attempt - 1), 10) if hint is None else min(
                        hint + 1.0, MAX_RETRY_DELAY_SECONDS
                    )
                    logger.warning(
                        "Retrying Gemini embedding in %.2fs (attempt %d).", delay, attempt + 1
                    )
                    time.sleep(delay)
            else:
                if self._db is not None and key.key is not None:
                    gemini_key_service.touch_key(self._db, key.key, model=self._model)
                return result
        raise AssertionError("Embedding requires at least one provider attempt.")

    def _max_attempts(self, minimum: int) -> int:
        """Allow enough attempts to try every pool key plus retries on the last one."""
        if not self._auto_switch:
            return minimum
        # pool_size keys + 1 extra retry on the final key, but at least minimum
        return max(self._pool_size + 1, minimum)

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        return self._embed(
            lambda client: client.embed_documents(texts, batch_size=DOCUMENT_BATCH_SIZE),
            attempts=self._max_attempts(self._MIN_BATCH_ATTEMPTS),
            wait=True,
        )

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed documents in rate-limited batches with retries (AC-04).

        A single large upload can produce more chunks than the free-tier Gemini
        minute window allows, so batches are paced instead of failing the whole
        document on the first 429.

        Args:
            texts (list[str]): A list of string documents to embed.

        Returns:
            list[list[float]]: A list of embedding vectors.
        """
        if not texts:
            return self._embed_batch([])

        vectors: list[list[float]] = []
        for start in range(0, len(texts), DOCUMENT_BATCH_SIZE):
            if start:
                time.sleep(BATCH_PACING_SECONDS)
            group = texts[start : start + DOCUMENT_BATCH_SIZE]
            for batch in _prepare_provider_batches(group, DOCUMENT_BATCH_SIZE):
                vectors.extend(self._embed_batch(batch))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        """Embed a single query string, rotating keys without backoff sleeps.

        Query embedding sits on the chat hot path, so a throttled key must be
        swapped immediately instead of waiting for a retry delay. Document
        batches keep their paced retries because uploads are not interactive.

        Args:
            text (str): The query string to embed.

        Returns:
            list[float]: The embedding vector for the query.
        """
        return self._embed(lambda client: client.embed_query(text), attempts=self._max_attempts(self._MIN_QUERY_ATTEMPTS))
