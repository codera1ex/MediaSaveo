"""Persistent Redis 24h pipeline metrics & recent failure log (survives zero-retention DB purge)."""

import contextlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from redis.asyncio import Redis

from core.security.redactor import redact_url

_METRICS_HASH_PREFIX = "metrics:pipeline:"
_RECENT_FAILURES_KEY = "metrics:recent_failures"
_METRICS_TTL_SECONDS = 48 * 3600
_FAILURES_TTL_SECONDS = 7 * 24 * 3600
_MAX_RECENT_FAILURES = 50


def _day_key(dt: datetime) -> str:
    return f"{_METRICS_HASH_PREFIX}{dt.strftime('%Y-%m-%d')}"


async def record_pipeline_outcome(
    redis_client: Redis | None,
    *,
    completed: bool,
    cache_hit: bool = False,
    direct_mode: bool = False,
    job_id: str | None = None,
    user_id: int | None = None,
    provider_id: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    url: str | None = None,
) -> None:
    """Increment 24h pipeline counters and record failure details in Redis."""
    if redis_client is None:
        return
    client = cast(Any, redis_client)
    now = datetime.now(UTC)
    key = _day_key(now)
    with contextlib.suppress(Exception):
        await client.hincrby(key, "total_jobs", 1)
        if direct_mode:
            await client.hincrby(key, "direct_jobs", 1)
        if completed:
            await client.hincrby(key, "completed_jobs", 1)
            if cache_hit:
                await client.hincrby(key, "cache_hits", 1)
        else:
            await client.hincrby(key, "failed_jobs", 1)
            entry = json.dumps(
                {
                    "job_id": job_id or "",
                    "user_id": int(user_id or 0),
                    "provider_id": provider_id or "unknown",
                    "error_code": error_code or "FAILED",
                    "error_message": (error_message or "No details")[:160],
                    "url": redact_url(url) if url else "",
                    "ts": now.strftime("%H:%M:%S UTC"),
                }
            )
            await client.lpush(_RECENT_FAILURES_KEY, entry)
            await client.ltrim(_RECENT_FAILURES_KEY, 0, _MAX_RECENT_FAILURES - 1)
            await client.expire(_RECENT_FAILURES_KEY, _FAILURES_TTL_SECONDS)
        await client.expire(key, _METRICS_TTL_SECONDS)


async def read_pipeline_metrics_24h(redis_client: Redis | None) -> dict[str, int]:
    """Read combined today + yesterday rolling pipeline counters from Redis."""
    empty = {
        "total_jobs_24h": 0,
        "completed_jobs_24h": 0,
        "failed_jobs_24h": 0,
        "cache_hits_24h": 0,
        "direct_jobs_24h": 0,
    }
    if redis_client is None:
        return empty
    client = cast(Any, redis_client)
    now = datetime.now(UTC)
    keys = [_day_key(now), _day_key(now - timedelta(days=1))]
    totals = dict(empty)
    with contextlib.suppress(Exception):
        for key in keys:
            raw = await client.hgetall(key)
            if not isinstance(raw, dict):
                continue
            totals["total_jobs_24h"] += int(raw.get("total_jobs", 0) or 0)
            totals["completed_jobs_24h"] += int(raw.get("completed_jobs", 0) or 0)
            totals["failed_jobs_24h"] += int(raw.get("failed_jobs", 0) or 0)
            totals["cache_hits_24h"] += int(raw.get("cache_hits", 0) or 0)
            totals["direct_jobs_24h"] += int(raw.get("direct_jobs", 0) or 0)
    return totals


async def read_recent_failures(
    redis_client: Redis | None,
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Return recent failure records from Redis."""
    if redis_client is None:
        return []
    client = cast(Any, redis_client)
    out: list[dict[str, Any]] = []
    with contextlib.suppress(Exception):
        raw_items = await client.lrange(_RECENT_FAILURES_KEY, 0, max(0, limit - 1))
        for raw in raw_items:
            with contextlib.suppress(Exception):
                parsed = json.loads(str(raw))
                if isinstance(parsed, dict):
                    out.append(parsed)
    return out


async def clear_recent_failures(redis_client: Redis | None) -> int:
    """Clear stored recent failure log entries in Redis."""
    if redis_client is None:
        return 0
    client = cast(Any, redis_client)
    with contextlib.suppress(Exception):
        length = int(await client.llen(_RECENT_FAILURES_KEY))
        await client.delete(_RECENT_FAILURES_KEY)
        return length
    return 0
