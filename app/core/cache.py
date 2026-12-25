"""Cache manager for NexaPilot AI to eliminate redundant LLM API calls."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.config import get_settings
from app.database.models import PromptCache
from app.logging_config import get_logger

logger = get_logger(__name__)


def _normalize_value(value: Any) -> Any:
    """Recursively normalizes values so semantically equivalent payloads hash identically."""
    if isinstance(value, str):
        return value.strip().lower()
    if isinstance(value, dict):
        return {str(k).strip().lower(): _normalize_value(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [_normalize_value(item) for item in value]
    return value


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def generate_prompt_hash(task_type: str, payload: dict) -> str:
    """Normalizes task type and payload and generates a unique SHA-256 hash key."""
    normalized_data = {
        "task_type": task_type.strip().lower(),
        "payload": _normalize_value(payload),
    }
    raw_str = json.dumps(normalized_data, sort_keys=True, default=str)
    return hashlib.sha256(raw_str.encode("utf-8")).hexdigest()


async def get_cached_response(db: AsyncSession, task_type: str, payload: dict) -> dict | None:
    """Checks if a non-expired cached response exists for the given prompt signature."""
    prompt_hash = generate_prompt_hash(task_type, payload)

    result = await db.execute(
        select(PromptCache).where(PromptCache.prompt_hash == prompt_hash)
    )
    cached_entry = result.scalars().first()

    if cached_entry:
        if cached_entry.expires_at is not None and _as_utc(cached_entry.expires_at) <= _utcnow():
            logger.info("cache_expired", prompt_hash=prompt_hash, task_type=task_type)
            return None
        logger.info("cache_hit", prompt_hash=prompt_hash, task_type=task_type)
        try:
            return json.loads(cached_entry.response_data)
        except json.JSONDecodeError as e:
            logger.warning("cache_entry_corrupt", prompt_hash=prompt_hash, error=str(e))
            return None

    logger.debug("cache_miss", prompt_hash=prompt_hash, task_type=task_type)
    return None


async def set_cached_response(
    db: AsyncSession,
    task_type: str,
    payload: dict,
    response_data: dict,
    ttl_seconds: int | None = None,
) -> None:
    """Saves or updates an agent response in the database cache with TTL expiration."""
    prompt_hash = generate_prompt_hash(task_type, payload)
    serialized = json.dumps(response_data, default=str)
    effective_ttl = (
        get_settings().cache_ttl_seconds if ttl_seconds is None else ttl_seconds
    )
    expires_at = (
        _utcnow() + timedelta(seconds=effective_ttl) if effective_ttl > 0 else None
    )

    try:
        result = await db.execute(
            select(PromptCache).where(PromptCache.prompt_hash == prompt_hash)
        )
        existing = result.scalars().first()
        if existing:
            existing.task_type = task_type
            existing.response_data = serialized
            existing.expires_at = expires_at
        else:
            db.add(
                PromptCache(
                    prompt_hash=prompt_hash,
                    task_type=task_type,
                    response_data=serialized,
                    expires_at=expires_at,
                )
            )
        await db.commit()
        logger.info("cache_stored", prompt_hash=prompt_hash, task_type=task_type)
    except Exception as e:
        await db.rollback()
        logger.error("cache_store_failed", error=str(e), prompt_hash=prompt_hash)
