"""Gemini multi-key registry: validation, encrypted storage, status, and selection."""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from google import genai
from sqlalchemy.orm import Session

from app.config import settings
from app.core.crypto import (
    SecretEncryptionError,
    decrypt_secret,
    encrypt_secret,
    secret_fingerprint,
)
from app.models.gemini_key import (
    GEMINI_KEY_ACTIVE,
    GEMINI_KEY_INVALID,
    GEMINI_KEY_PAUSED,
    GeminiApiKey,
    GeminiKeyModelCooldown,
)
from app.models.system_config import SystemConfig
from app.services.llm import retry as retry_policy

logger = logging.getLogger(__name__)

STATUS_ACTIVE = GEMINI_KEY_ACTIVE
STATUS_PAUSED = GEMINI_KEY_PAUSED
STATUS_INVALID = GEMINI_KEY_INVALID
STATUS_COOLDOWN = "cooldown"
STATUSES = (STATUS_ACTIVE, STATUS_PAUSED, STATUS_INVALID)

CHAT_MODEL_CONFIG_KEY = "gemini_chat_model"
AUTO_SWITCH_CONFIG_KEY = "gemini_auto_switch"
FALLBACK_CHAT_MODEL = "models/gemini-3.5-flash-lite"
PACIFIC = ZoneInfo("America/Los_Angeles")
DEFAULT_COOLDOWN_SECONDS = 60.0
QUOTA_EXHAUSTED_COOLDOWN_SECONDS = 86_400.0
TIMEOUT_COOLDOWN_SECONDS = 30.0
MAX_ERROR_LENGTH = 1000

_RETRY_PATTERNS = (
    re.compile(r"[\"']retryDelay[\"']:\s*[\"'](\d+(?:\.\d+)?)s[\"']"),
    re.compile(r"retry in (\d+(?:\.\d+)?)s", re.IGNORECASE),
)
_DAILY_QUOTA_PATTERN = re.compile(r"\bper\s+day\b|perday|\bdaily\b")
_HTTP_STATUS_PATTERN = re.compile(r"(?:^\s*|\):\s*|\bhttp\s+)(400|401|403)\b")


class GeminiKeyError(ValueError):
    """A key cannot be stored, selected, or used safely."""


@dataclass(frozen=True)
class ResolvedGeminiKey:
    """A usable plaintext key selected for one provider call."""

    api_key: str
    key_id: uuid.UUID | None
    key_name: str
    key: GeminiApiKey | None = None


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _now(value: datetime | None = None) -> datetime:
    return _utc(value) or datetime.now(UTC)


def _next_day_start(value: datetime) -> datetime:
    local = value.astimezone(PACIFIC)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return start.astimezone(UTC)


def next_reset_at(now: datetime | None = None) -> datetime:
    """Return the next midnight Pacific Time (Google AI Studio daily quota reset) in UTC."""
    return _next_day_start(_now(now))


def model_id(model: str) -> str:
    return model.rsplit("/", maxsplit=1)[-1].strip().lower()


def _is_chat_model(model: str) -> bool:
    name = model_id(model)
    if not name.startswith("gemini"):
        return False
    blocked = (
        "audio",
        "computer-use",
        "computer_use",
        "deep-research",
        "embedding",
        "image",
        "imagen",
        "live",
        "lyria",
        "music",
        "nano-banana",
        "robotics",
        "transcribe",
        "tts",
        "veo",
        "video",
    )
    return not any(token in name for token in blocked)


def list_models(api_key: str) -> list[str]:
    """Validate a key against models.list() and return the full model ids."""

    try:
        with genai.Client(api_key=api_key) as client:
            names = [model.name for model in client.models.list() if model.name]
    except Exception as error:
        raise GeminiKeyError("Gemini rejected this API key.") from error
    if not names:
        raise GeminiKeyError("Gemini returned no models for this API key.")
    return names


def create_key(
    db: Session,
    *,
    name: str,
    api_key: str,
    account_label: str | None = None,
    project_label: str | None = None,
    priority: int = 100,
    max_daily_requests: int = 1500,
) -> GeminiApiKey:
    """Validate, encrypt, and persist a new Gemini key."""

    name = name.strip()
    api_key = api_key.strip()
    if not name:
        raise GeminiKeyError("Key name is required.")
    if not api_key:
        raise GeminiKeyError("Gemini API key is required.")
    if db.query(GeminiApiKey).filter(GeminiApiKey.name == name).first():
        raise GeminiKeyError(f"A Gemini key named '{name}' already exists.")
    fingerprint = secret_fingerprint(api_key)
    if db.query(GeminiApiKey).filter(GeminiApiKey.key_fingerprint == fingerprint).first():
        raise GeminiKeyError("This Gemini API key already exists.")

    models = list_models(api_key)
    key = GeminiApiKey(
        name=name,
        account_label=(account_label or "").strip() or None,
        project_label=(project_label or "").strip() or None,
        encrypted_key=encrypt_secret(api_key),
        key_prefix=api_key[:4],
        key_last4=api_key[-4:],
        key_fingerprint=fingerprint,
        available_models=models,
        status=STATUS_ACTIVE,
        priority=priority,
        daily_requests=0,
        max_daily_requests=max_daily_requests,
    )
    db.add(key)
    db.commit()
    db.refresh(key)
    return key


def update_key(
    db: Session,
    key: GeminiApiKey,
    *,
    name: str | None = None,
    account_label: str | None = None,
    project_label: str | None = None,
    priority: int | None = None,
    max_daily_requests: int | None = None,
) -> GeminiApiKey:
    """Update non-secret metadata."""

    if name is not None:
        cleaned = name.strip()
        if not cleaned:
            raise GeminiKeyError("Key name is required.")
        duplicate = (
            db.query(GeminiApiKey)
            .filter(GeminiApiKey.name == cleaned, GeminiApiKey.id != key.id)
            .first()
        )
        if duplicate:
            raise GeminiKeyError(f"A Gemini key named '{cleaned}' already exists.")
        key.name = cleaned
    if account_label is not None:
        key.account_label = account_label.strip() or None
    if project_label is not None:
        key.project_label = project_label.strip() or None
    if priority is not None:
        key.priority = priority
    if max_daily_requests is not None:
        key.max_daily_requests = max_daily_requests
    db.commit()
    db.refresh(key)
    return key


def set_status(db: Session, key: GeminiApiKey, status: str) -> GeminiApiKey:
    """Pause, resume, or mark a key invalid."""

    if status not in STATUSES:
        raise GeminiKeyError(f"Unknown Gemini key status: {status}")
    key.status = status
    if status == STATUS_ACTIVE:
        key.cooldown_until = None
        key.last_error = ""
        db.query(GeminiKeyModelCooldown).filter(
            GeminiKeyModelCooldown.key_id == key.id
        ).delete(synchronize_session=False)
    db.commit()
    db.refresh(key)
    if status == STATUS_ACTIVE:
        db.expire(key, ["model_cooldowns"])
    return key


def delete_key(db: Session, key: GeminiApiKey) -> None:
    db.delete(key)
    db.commit()


def decrypt_key(key: GeminiApiKey) -> str:
    try:
        return decrypt_secret(key.encrypted_key)
    except SecretEncryptionError as error:
        raise GeminiKeyError(str(error)) from error


def masked_key(key: GeminiApiKey) -> str:
    return f"{key.key_prefix}...{key.key_last4}"


def effective_status(
    key: GeminiApiKey,
    *,
    model: str | None = None,
    now: datetime | None = None,
) -> str:
    """Status shown to admins: cooldown is temporary, paused/invalid are deliberate."""

    if key.status != STATUS_ACTIVE:
        return key.status
    current = _now(now)
    cooldown = _utc(key.cooldown_until)
    if cooldown is not None and cooldown > current:
        return STATUS_COOLDOWN
    if model is not None:
        wanted = model_id(model)
        for item in getattr(key, "model_cooldowns", None) or ():
            if item.model_id == wanted:
                item_cooldown = _utc(item.cooldown_until)
                if item_cooldown is not None and item_cooldown > current:
                    return STATUS_COOLDOWN
    return STATUS_ACTIVE


def _check_and_reset_daily_quota(key: GeminiApiKey, now: datetime) -> bool:
    """Reset daily_requests if last_used_at is from a previous calendar day (in Pacific Time)."""
    if key.last_used_at is not None:
        last = _utc(key.last_used_at)
        if last is not None:
            now_pt = now.astimezone(PACIFIC)
            last_pt = last.astimezone(PACIFIC)
            if now_pt.date() > last_pt.date() or (now - last).total_seconds() >= 86400:
                key.daily_requests = 0
                return True
    return False


def touch_key(
    db: Session,
    key: GeminiApiKey,
    *,
    model: str | None = None,
    now: datetime | None = None,
) -> None:
    """Mark a successful use and clear an expired cooldown/error."""

    key = _lock_key(db, key)
    if key is None:
        return
    current = _now(now)
    _check_and_reset_daily_quota(key, current)
    key.daily_requests = (getattr(key, "daily_requests", 0) or 0) + 1
    key.last_used_at = current
    cooldown = _utc(key.cooldown_until)
    if key.status == STATUS_ACTIVE and (cooldown is None or cooldown <= current):
        key.cooldown_until = None
        key.last_error = ""
    if model is not None and key.status == STATUS_ACTIVE:
        wanted = model_id(model)
        expired_ids = [
            row.id
            for row in db.query(GeminiKeyModelCooldown)
            .filter(
                GeminiKeyModelCooldown.key_id == key.id,
                GeminiKeyModelCooldown.model_id == wanted,
            )
            .all()
            if (_utc(row.cooldown_until) or current) <= current
        ]
        if expired_ids:
            db.query(GeminiKeyModelCooldown).filter(
                GeminiKeyModelCooldown.id.in_(expired_ids)
            ).delete(synchronize_session=False)
    db.commit()


def _lock_key(db: Session, key: GeminiApiKey) -> GeminiApiKey | None:
    """Read the current row before updating state shared by provider requests."""
    return db.get(GeminiApiKey, key.id, populate_existing=True, with_for_update=True)


def _supports_model(key: GeminiApiKey, model: str) -> bool:
    if not key.available_models:
        return True
    wanted = model_id(model)
    # Decisions API models are not advertised by the generative Models API.
    if wanted == model_id(settings.decision_model):
        return True
    return any(model_id(candidate) == wanted for candidate in key.available_models)


def select_key(
    db: Session,
    *,
    model: str,
    now: datetime | None = None,
    exclude_ids: set[uuid.UUID] | None = None,
    preferred_id: uuid.UUID | None = None,
) -> GeminiApiKey | None:
    """Choose the highest-priority healthy key that can serve ``model``.

    Uses sequential failover: sticks to the highest-priority active key until its
    daily quota is exhausted or rate limit cooldown is active, then falls over to the next key.
    """

    current = _now(now)
    excluded = exclude_ids or set()
    wanted_model = model_id(model)
    model_cooled_ids = {
        row.key_id
        for row in db.query(GeminiKeyModelCooldown)
        .filter(GeminiKeyModelCooldown.model_id == wanted_model)
        .all()
        if (_utc(row.cooldown_until) or current) > current
    }
    candidates = (
        db.query(GeminiApiKey)
        .filter(GeminiApiKey.status == STATUS_ACTIVE)
        .order_by(GeminiApiKey.priority.asc(), GeminiApiKey.created_at.asc())
        .populate_existing()
        .all()
    )
    eligible: list[GeminiApiKey] = []
    for key in candidates:
        if key.id in excluded or key.id in model_cooled_ids:
            continue
        if _check_and_reset_daily_quota(key, current):
            db.commit()

        cooldown = _utc(key.cooldown_until)
        if cooldown is not None and cooldown > current:
            continue
        if not _supports_model(key, model):
            continue
        eligible.append(key)

    eligible.sort(
        key=lambda key: (
            0 if preferred_id is not None and key.id == preferred_id else 1,
            key.priority,
            _utc(key.last_used_at) or datetime.min.replace(tzinfo=UTC),
            _utc(key.created_at) or datetime.min.replace(tzinfo=UTC),
            str(key.id),
        )
    )
    return eligible[0] if eligible else None


def resolve_key(
    db: Session,
    *,
    model: str,
    now: datetime | None = None,
    exclude_ids: set[uuid.UUID] | None = None,
    preferred_id: uuid.UUID | None = None,
    exclude_registered_env: bool = False,
    skip_undecryptable: bool = False,
) -> ResolvedGeminiKey | None:
    """Resolve a DB key first, then fall back to GOOGLE_API_KEY/GEMINI_API_KEY."""

    excluded = set(exclude_ids or ())
    while key := select_key(
        db, model=model, now=now, exclude_ids=excluded, preferred_id=preferred_id
    ):
        try:
            api_key = decrypt_key(key)
        except GeminiKeyError:
            if not skip_undecryptable:
                raise
            logger.warning("Skipping unreadable Gemini pool key %s.", key.id)
            excluded.add(key.id)
            continue
        return ResolvedGeminiKey(
            api_key=api_key,
            key_id=key.id,
            key_name=key.name,
            key=key,
        )
    env_key = settings.google_api_key
    if env_key is not None:
        raw = env_key.get_secret_value() if hasattr(env_key, "get_secret_value") else env_key
        raw = str(raw).strip()
        if raw:
            if exclude_registered_env and (
                db.query(GeminiApiKey.id)
                .filter(GeminiApiKey.key_fingerprint == secret_fingerprint(raw))
                .first() is not None
            ):
                return None
            return ResolvedGeminiKey(api_key=raw, key_id=None, key_name="Environment")
    return None


def retry_delay_seconds(error: str | BaseException) -> float | None:
    """Read a Gemini RetryInfo delay or the equivalent text hint."""
    message = str(error)
    for pattern in _RETRY_PATTERNS:
        match = pattern.search(message)
        if match:
            return float(match.group(1))
    return None


def is_daily_quota_error(error: str | BaseException) -> bool:
    """Recognize daily quota wording and quota IDs such as RequestsPerDay."""
    message = str(error).lower()
    return _DAILY_QUOTA_PATTERN.search(message) is not None and any(
        marker in message for marker in ("quota", "resource_exhausted", "limit exceeded")
    )


def classify_key_failure(error: str | BaseException) -> str:
    """Decide whether a provider error warrants switching, cooling, or invalidating a key."""
    message = str(error).lower()
    exception = error if isinstance(error, BaseException) else RuntimeError(error)
    cause = exception.__cause__ or exception
    code = retry_policy.status_code(exception) or retry_policy.status_code(cause)
    if code is None and (match := _HTTP_STATUS_PATTERN.search(message)):
        code = int(match.group(1))

    if code == 401 or any(
        marker in message
        for marker in ("api key not valid", "api key is invalid", "api_key_invalid", "unauthenticated")
    ):
        return "invalid"
    if code == 400 or "invalid_argument" in message:
        return "request"
    if is_daily_quota_error(error):
        return "daily_quota"
    if any(
        marker in message
        for marker in ("insufficient_quota", "credit_balance_exhausted", "no credits remaining")
    ):
        return "credits"
    if code == 403 or "permission_denied" in message:
        return "permission"
    if code == 408 or "exceeded your current quota" in message or "timed out" in message:
        return "transient"

    classification = retry_policy.classify(cause)
    if classification == "unknown" and cause is not exception:
        classification = retry_policy.classify(exception)
    return "request" if classification == "permanent" else classification


def active_key_count(db: Session) -> int:
    """Count active pool keys (used to size rotation attempts)."""

    return db.query(GeminiApiKey.id).filter(GeminiApiKey.status == STATUS_ACTIVE).count()


def has_configured_keys(db: Session) -> bool:
    """Return True when at least one pool key or environment key is configured."""

    if db.query(GeminiApiKey.id).first() is not None:
        return True
    env_key = settings.google_api_key
    if env_key is None:
        return False
    raw = env_key.get_secret_value() if hasattr(env_key, "get_secret_value") else env_key
    return bool(str(raw).strip())


def _upsert_model_cooldown(
    db: Session,
    *,
    key: GeminiApiKey,
    model: str,
    limit_type: str,
    cooldown: datetime,
    message: str,
) -> None:
    wanted_model = model_id(model)
    row = (
        db.query(GeminiKeyModelCooldown)
        .filter(
            GeminiKeyModelCooldown.key_id == key.id,
            GeminiKeyModelCooldown.model_id == wanted_model,
            GeminiKeyModelCooldown.limit_type == limit_type,
        )
        .first()
    )
    truncated = message[:MAX_ERROR_LENGTH]
    if row is None:
        db.add(
            GeminiKeyModelCooldown(
                key_id=key.id,
                model_id=wanted_model,
                limit_type=limit_type,
                cooldown_until=cooldown,
                last_error=truncated,
            )
        )
        return
    previous = _utc(row.cooldown_until)
    if previous is not None and previous > cooldown:
        return
    row.cooldown_until = cooldown
    row.last_error = truncated


def mark_key_failure(
    db: Session,
    key: GeminiApiKey,
    error: str | BaseException,
    *,
    model: str | None = None,
    now: datetime | None = None,
) -> None:
    """Disable invalid keys and cool down rate-limited/transient ones.

    When ``model`` is provided, model-specific limits (daily quota, rate limit,
    timeout) are isolated to ``(key_id, model_id, limit_type)`` so a throttled
    embedding model does not block chat models on the same project/key.
    """

    current = _now(now)
    kind = classify_key_failure(error)
    if kind == "request":
        return

    key = _lock_key(db, key)
    if key is None:
        return
    if key.status != STATUS_ACTIVE:
        db.commit()
        return

    message = str(error)
    if kind == "invalid":
        key.status = STATUS_INVALID
        key.cooldown_until = None
        key.last_error = message[:MAX_ERROR_LENGTH]
        db.commit()
        return

    is_timeout = isinstance(error, TimeoutError) or "timed out" in message.lower()
    if kind == "daily_quota":
        cooldown = next_reset_at(current)
        limit_type = "daily_quota"
    elif kind == "credits":
        cooldown = current + timedelta(seconds=QUOTA_EXHAUSTED_COOLDOWN_SECONDS)
        limit_type = "credits"
    elif is_timeout:
        cooldown = current + timedelta(seconds=TIMEOUT_COOLDOWN_SECONDS)
        limit_type = "timeout"
    else:
        delay = retry_delay_seconds(error)
        seconds = DEFAULT_COOLDOWN_SECONDS if delay is None else delay
        cooldown = current + timedelta(seconds=seconds)
        limit_type = "rate_limit"

    if model is not None and kind not in {"credits", "permission"}:
        _upsert_model_cooldown(
            db,
            key=key,
            model=model,
            limit_type=limit_type,
            cooldown=cooldown,
            message=message,
        )
        db.commit()
        return

    previous = _utc(key.cooldown_until)
    if previous is not None and previous > cooldown and (
        kind != "daily_quota" or is_daily_quota_error(key.last_error)
    ):
        db.commit()
        return
    key.cooldown_until = cooldown
    key.last_error = message[:MAX_ERROR_LENGTH]
    db.commit()


def get_chat_model(db: Session) -> str:
    """Active chat model from SystemConfig, falling back to the code default."""

    row = db.get(SystemConfig, CHAT_MODEL_CONFIG_KEY)
    value = (row.value if row else "").strip()
    return value or settings.llm_model


def available_chat_models(db: Session) -> list[str]:
    """Union of chat-capable models visible to the admin's active keys."""

    models: set[str] = set()
    for key in db.query(GeminiApiKey).filter(GeminiApiKey.status == STATUS_ACTIVE).all():
        for model in key.available_models or []:
            if _is_chat_model(model):
                models.add(model)
    models.add(settings.llm_model)
    models.add(FALLBACK_CHAT_MODEL)
    return sorted(models)


def set_chat_model(db: Session, model: str) -> str:
    """Persist the chat model only when at least one active key exposes it."""

    model = model.strip()
    if not model:
        raise GeminiKeyError("Chat model is required.")
    known = {model_id(candidate) for candidate in available_chat_models(db)}
    if model_id(model) not in known:
        raise GeminiKeyError(f"Model '{model}' is not available on any active Gemini key.")
    row = db.get(SystemConfig, CHAT_MODEL_CONFIG_KEY)
    if row is None:
        row = SystemConfig(key=CHAT_MODEL_CONFIG_KEY, value=model)
        db.add(row)
    else:
        row.value = model
    db.commit()
    return model


def get_auto_switch(db: Session) -> bool:
    """Whether a failed key should rotate to the next healthy key."""

    row = db.get(SystemConfig, AUTO_SWITCH_CONFIG_KEY)
    if row is None:
        return True
    return row.value.strip().lower() not in {"0", "false", "no", "off"}


def set_auto_switch(db: Session, enabled: bool) -> bool:
    """Persist the admin's auto-switch preference."""

    row = db.get(SystemConfig, AUTO_SWITCH_CONFIG_KEY)
    value = "true" if enabled else "false"
    if row is None:
        db.add(SystemConfig(key=AUTO_SWITCH_CONFIG_KEY, value=value))
    else:
        row.value = value
    db.commit()
    return enabled
