"""Redis-backed async job queue, concurrency limits, cancellation signals, and progress pub/sub."""

import asyncio
import contextlib
import json
import secrets
import time
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from pydantic import BaseModel, Field
from redis.asyncio import Redis

from core.contracts.media import DiscoveryResult

DISCOVERY_QUEUE_KEY = "queue:discover"
DISCOVERY_INFLIGHT_KEY = "queue:discover:inflight"
DISCOVERY_LEASES_KEY = "queue:discover:leases"
DISCOVERY_OWNERS_KEY = "queue:discover:owners"
BROWSER_DISCOVERY_QUEUE_KEY = "queue:browser_discover"
BROWSER_INFLIGHT_KEY = "queue:browser_discover:inflight"
BROWSER_LEASES_KEY = "queue:browser_discover:leases"
BROWSER_OWNERS_KEY = "queue:browser_discover:owners"
PROCESSING_QUEUE_KEY = "queue:process"
PROCESSING_INFLIGHT_KEY = "queue:process:inflight"
PROCESSING_LEASES_KEY = "queue:process:leases"
PROCESSING_OWNERS_KEY = "queue:process:owners"
PROCESSING_ATTEMPTS_KEY = "queue:process:attempts"
PROCESSING_DEAD_LETTER_KEY = "queue:process:dead_letter"
DEFAULT_MAX_RECOVERY_ATTEMPTS = 3
DELIVERY_DONE_KEY_PREFIX = "delivery:done:"
ALBUM_BATCH_KEY_PREFIX = "delivery:album_batches:"
PROGRESS_TERMINAL_KEY_PREFIX = "progress:terminal:"
DEFAULT_LEASE_SECONDS = 300.0
PROGRESS_CHANNEL = "progress_events"
PROGRESS_TERMINAL_LIST_KEY = "progress:terminal_events"
PROGRESS_TERMINAL_MAX_LEN = 200
RUNTIME_STARTUP_KEY_PREFIX = "runtime:started_at:"
WORKER_HEARTBEAT_KEY_PREFIX = "runtime:heartbeat:"
SINGLEFLIGHT_KEY_PREFIX = "singleflight:"
RATE_LIMIT_KEY_PREFIX = "ratelimit:user:"
DISCOVERY_CACHE_KEY_PREFIX = "cache:discovery:"
REDIRECT_CACHE_KEY_PREFIX = "cache:redirect:"
DEFAULT_STALE_MAX_AGE_SECONDS = 120.0
STALE_GRACE_SECONDS = 3.0


def _to_unix_timestamp(value: float | int | datetime | None) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.timestamp()
    return None


def is_request_stale(
    created_at: float | int | datetime | None,
    *,
    started_at: float | None = None,
    max_age_seconds: float = DEFAULT_STALE_MAX_AGE_SECONDS,
    grace_seconds: float = STALE_GRACE_SECONDS,
    now_ts: float | None = None,
) -> bool:
    """Return True if a request is older than max_age_seconds or predates startup boundary."""
    ts = _to_unix_timestamp(created_at)
    if ts is None:
        return False
    current = now_ts if now_ts is not None else time.time()
    if max_age_seconds > 0 and (current - ts) > max_age_seconds:
        return True
    return bool(started_at is not None and ts < (started_at - grace_seconds))


class DiscoveryTask(BaseModel):
    """Payload queued for background discovery workers."""

    job_id: str
    user_id: int
    chat_id: int
    url: str
    status_message_id: int = 0
    prefer_audio: bool = False
    attempt: int = Field(default=1, ge=1)
    enqueued_at: float = Field(default_factory=time.time)
    request_id: str | None = None


class ProcessingTask(BaseModel):
    """Payload queued for background download/FFmpeg/delivery workers."""

    job_id: str
    user_id: int
    chat_id: int
    status_message_id: int
    item_index: int
    format_signature: str
    attempt: int = Field(default=1, ge=1)
    enqueued_at: float = Field(default_factory=time.time)
    request_id: str | None = None
    discovery_ms: float | None = None
    redirect_ms: float | None = None
    extract_ms: float | None = None
    direct_mode: bool = False
    source_url: str | None = None
    url_hash: str | None = None
    prefer_audio: bool = False
    cache_hit: bool = False


class ProgressEvent(BaseModel):
    """Live progress payload published by workers for ThrottledProgressUpdater."""

    job_id: str
    chat_id: int
    message_id: int
    stage: str
    title: str | None = None
    percent: float | None = None
    detail: str | None = None
    completed: bool = False


@dataclass(frozen=True, slots=True)
class ClaimedDiscoveryTask:
    """Leased discovery or browser-discovery task with its unique worker claim owner token."""

    task: DiscoveryTask
    owner_id: str


@dataclass(frozen=True, slots=True)
class ClaimedProcessingTask:
    """Leased processing task with its unique worker claim owner token."""

    task: ProcessingTask
    owner_id: str


_ACQUIRE_USER_SLOT_LUA = """
local current = redis.call('SCARD', KEYS[1])
if current >= tonumber(ARGV[1]) then
    return 0
end
redis.call('SADD', KEYS[1], ARGV[2])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
return 1
"""

_CLAIM_PROCESSING_LUA = """
local raw = redis.call('RPOP', KEYS[1])
if not raw then
    return nil
end
local decoded = cjson.decode(raw)
local job_id = tostring(decoded['job_id'])
redis.call('HSET', KEYS[2], job_id, raw)
redis.call('ZADD', KEYS[3], tonumber(ARGV[1]), job_id)
redis.call('HSET', KEYS[4], job_id, ARGV[2])
return {job_id, raw}
"""

_RENEW_LEASE_LUA = """
local current_owner = redis.call('HGET', KEYS[2], ARGV[1])
if not current_owner or current_owner ~= ARGV[2] then
    return 0
end
redis.call('ZADD', KEYS[1], tonumber(ARGV[3]), ARGV[1])
return 1
"""

_ACK_PROCESSING_LUA = """
local current_owner = redis.call('HGET', KEYS[3], ARGV[1])
if ARGV[2] ~= '' and current_owner and current_owner ~= ARGV[2] then
    return 0
end
local removed = redis.call('HDEL', KEYS[1], ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('HDEL', KEYS[3], ARGV[1])
return removed
"""

_REQUEUE_CLAIMED_LUA = """
local current_owner = redis.call('HGET', KEYS[4], ARGV[1])
if ARGV[2] ~= '' and current_owner and current_owner ~= ARGV[2] then
    return 0
end
local raw = redis.call('HGET', KEYS[2], ARGV[1])
redis.call('HDEL', KEYS[2], ARGV[1])
redis.call('ZREM', KEYS[3], ARGV[1])
redis.call('HDEL', KEYS[4], ARGV[1])
if raw then
    redis.call('LPUSH', KEYS[1], raw)
    return 1
end
return 0
"""

_RECOVER_EXPIRED_LEASES_LUA = """
local expired = redis.call('ZRANGEBYSCORE', KEYS[3], '-inf', ARGV[1], 'LIMIT', 0, tonumber(ARGV[2]))
local recovered = {}
for _, job_id in ipairs(expired) do
    local raw = redis.call('HGET', KEYS[2], job_id)
    redis.call('ZREM', KEYS[3], job_id)
    redis.call('HDEL', KEYS[2], job_id)
    redis.call('HDEL', KEYS[4], job_id)
    if raw then
        redis.call('LPUSH', KEYS[1], raw)
        table.insert(recovered, job_id)
    end
end
return recovered
"""


class RedisJobQueue:
    """Manages durable job queues, per-user concurrency, cancellation, and progress pub/sub."""

    def __init__(self, redis_client: Redis) -> None:
        self._redis = redis_client
        self._fallback_lock = asyncio.Lock()

    @staticmethod
    def _active_user_set(user_id: int) -> str:
        return f"active_jobs:user:{user_id}"

    @staticmethod
    def _cancel_key(job_id: str) -> str:
        return f"cancel:{job_id}"

    async def try_acquire_user_slot(
        self,
        *,
        user_id: int,
        job_id: str,
        max_concurrent: int,
    ) -> bool:
        """Atomically reserve an active job slot for user_id if below max_concurrent."""
        key = self._active_user_set(user_id)
        if hasattr(self._redis, "eval"):
            with contextlib.suppress(NotImplementedError):
                res = await cast(
                    Awaitable[int],
                    self._redis.eval(
                        _ACQUIRE_USER_SLOT_LUA,
                        1,
                        key,
                        str(max_concurrent),
                        job_id,
                        "7200",
                    ),
                )
                return bool(int(res))
        current = int(await cast(Awaitable[int], self._redis.scard(key)))
        if current >= max_concurrent:
            return False
        await cast(Awaitable[int], self._redis.sadd(key, job_id))
        await self._redis.expire(key, 7200)
        return True

    async def release_user_slot(self, *, user_id: int, job_id: str) -> None:
        """Release a user's active job slot upon completion, failure, or cancellation."""
        await cast(Awaitable[int], self._redis.srem(self._active_user_set(user_id), job_id))

    async def list_active_user_jobs(self, *, user_id: int) -> list[str]:
        """Return active job IDs currently holding a concurrency slot for user_id."""
        if not hasattr(self._redis, "smembers"):
            return []
        members = await cast(
            Awaitable[set[str]],
            self._redis.smembers(self._active_user_set(user_id)),
        )
        return [str(m) for m in members]

    async def enqueue_discovery(self, task: DiscoveryTask) -> None:
        """Push a discovery task onto Redis."""
        await cast(Awaitable[int], self._redis.lpush(DISCOVERY_QUEUE_KEY, task.model_dump_json()))

    async def dequeue_discovery(self, timeout_seconds: int = 5) -> DiscoveryTask | None:
        """Claim a discovery task (backward-compatible wrapper)."""
        claimed = await self.claim_discovery(timeout_seconds=timeout_seconds)
        return claimed.task if claimed is not None else None

    async def claim_discovery(
        self,
        *,
        timeout_seconds: float = 5.0,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        owner_id: str | None = None,
        now_ts: float | None = None,
    ) -> ClaimedDiscoveryTask | None:
        """Atomically claim a discovery task with a worker lease."""
        return await self._claim_discovery_from_queue(
            queue_key=DISCOVERY_QUEUE_KEY,
            inflight_key=DISCOVERY_INFLIGHT_KEY,
            leases_key=DISCOVERY_LEASES_KEY,
            owners_key=DISCOVERY_OWNERS_KEY,
            timeout_seconds=timeout_seconds,
            lease_seconds=lease_seconds,
            owner_id=owner_id,
            now_ts=now_ts,
        )

    async def ack_discovery(self, job_id: str, *, owner_id: str | None = None) -> bool:
        """Idempotently acknowledge completion of a claimed discovery task."""
        return await self._ack_queue(
            inflight_key=DISCOVERY_INFLIGHT_KEY,
            leases_key=DISCOVERY_LEASES_KEY,
            owners_key=DISCOVERY_OWNERS_KEY,
            job_id=job_id,
            owner_id=owner_id,
        )

    async def requeue_claimed_discovery(
        self, job_id: str, *, owner_id: str | None = None
    ) -> bool:
        """Return a claimed discovery task back to the pending queue."""
        return await self._requeue_claimed_queue(
            queue_key=DISCOVERY_QUEUE_KEY,
            inflight_key=DISCOVERY_INFLIGHT_KEY,
            leases_key=DISCOVERY_LEASES_KEY,
            owners_key=DISCOVERY_OWNERS_KEY,
            job_id=job_id,
            owner_id=owner_id,
        )

    async def recover_expired_discovery_leases(
        self, *, now_ts: float | None = None, limit: int = 50
    ) -> list[str]:
        """Requeue discovery tasks whose worker leases have expired."""
        return await self._recover_queue_leases(
            queue_key=DISCOVERY_QUEUE_KEY,
            inflight_key=DISCOVERY_INFLIGHT_KEY,
            leases_key=DISCOVERY_LEASES_KEY,
            owners_key=DISCOVERY_OWNERS_KEY,
            now_ts=now_ts,
            limit=limit,
        )

    async def enqueue_browser_discovery(self, task: DiscoveryTask) -> None:
        """Push a JS-rendered discovery task onto the isolated browser queue."""
        await cast(
            Awaitable[int],
            self._redis.lpush(BROWSER_DISCOVERY_QUEUE_KEY, task.model_dump_json()),
        )

    async def dequeue_browser_discovery(self, timeout_seconds: int = 5) -> DiscoveryTask | None:
        """Claim a browser discovery task (backward-compatible wrapper)."""
        claimed = await self.claim_browser_discovery(timeout_seconds=timeout_seconds)
        return claimed.task if claimed is not None else None

    async def claim_browser_discovery(
        self,
        *,
        timeout_seconds: float = 5.0,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        owner_id: str | None = None,
        now_ts: float | None = None,
    ) -> ClaimedDiscoveryTask | None:
        """Atomically claim a browser discovery task with a worker lease."""
        return await self._claim_discovery_from_queue(
            queue_key=BROWSER_DISCOVERY_QUEUE_KEY,
            inflight_key=BROWSER_INFLIGHT_KEY,
            leases_key=BROWSER_LEASES_KEY,
            owners_key=BROWSER_OWNERS_KEY,
            timeout_seconds=timeout_seconds,
            lease_seconds=lease_seconds,
            owner_id=owner_id,
            now_ts=now_ts,
        )

    async def ack_browser_discovery(self, job_id: str, *, owner_id: str | None = None) -> bool:
        """Idempotently acknowledge completion of a claimed browser discovery task."""
        return await self._ack_queue(
            inflight_key=BROWSER_INFLIGHT_KEY,
            leases_key=BROWSER_LEASES_KEY,
            owners_key=BROWSER_OWNERS_KEY,
            job_id=job_id,
            owner_id=owner_id,
        )

    async def requeue_claimed_browser_discovery(
        self, job_id: str, *, owner_id: str | None = None
    ) -> bool:
        """Return a claimed browser discovery task back to the pending queue."""
        return await self._requeue_claimed_queue(
            queue_key=BROWSER_DISCOVERY_QUEUE_KEY,
            inflight_key=BROWSER_INFLIGHT_KEY,
            leases_key=BROWSER_LEASES_KEY,
            owners_key=BROWSER_OWNERS_KEY,
            job_id=job_id,
            owner_id=owner_id,
        )

    async def recover_expired_browser_discovery_leases(
        self, *, now_ts: float | None = None, limit: int = 50
    ) -> list[str]:
        """Requeue browser discovery tasks whose worker leases have expired."""
        return await self._recover_queue_leases(
            queue_key=BROWSER_DISCOVERY_QUEUE_KEY,
            inflight_key=BROWSER_INFLIGHT_KEY,
            leases_key=BROWSER_LEASES_KEY,
            owners_key=BROWSER_OWNERS_KEY,
            now_ts=now_ts,
            limit=limit,
        )

    async def _claim_discovery_from_queue(
        self,
        *,
        queue_key: str,
        inflight_key: str,
        leases_key: str,
        owners_key: str,
        timeout_seconds: float,
        lease_seconds: float,
        owner_id: str | None,
        now_ts: float | None,
    ) -> ClaimedDiscoveryTask | None:
        raw_claimed = await self._claim_raw_from_queue(
            queue_key=queue_key,
            inflight_key=inflight_key,
            leases_key=leases_key,
            owners_key=owners_key,
            timeout_seconds=timeout_seconds,
            lease_seconds=lease_seconds,
            owner_id=owner_id,
            now_ts=now_ts,
        )
        if raw_claimed is None:
            return None
        raw_json, worker_owner = raw_claimed
        return ClaimedDiscoveryTask(
            task=DiscoveryTask.model_validate_json(raw_json),
            owner_id=worker_owner,
        )

    async def enqueue_processing(self, task: ProcessingTask) -> None:
        """Push a processing task onto Redis."""
        await cast(Awaitable[int], self._redis.lpush(PROCESSING_QUEUE_KEY, task.model_dump_json()))

    async def dequeue_processing(self, timeout_seconds: int = 5) -> ProcessingTask | None:
        """Claim a processing task (backward-compatible wrapper)."""
        claimed = await self.claim_processing(timeout_seconds=timeout_seconds)
        return claimed.task if claimed is not None else None

    async def _claim_raw_from_queue(
        self,
        *,
        queue_key: str,
        inflight_key: str,
        leases_key: str,
        owners_key: str,
        timeout_seconds: float,
        lease_seconds: float,
        owner_id: str | None,
        now_ts: float | None,
    ) -> tuple[str, str] | None:
        worker_owner = owner_id or secrets.token_hex(12)
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))

        while True:
            ts = now_ts if now_ts is not None else time.time()
            expires_at = ts + max(1.0, float(lease_seconds))

            if hasattr(self._redis, "eval"):
                with contextlib.suppress(NotImplementedError):
                    raw_res = await cast(
                        Awaitable[list[str] | None],
                        self._redis.eval(
                            _CLAIM_PROCESSING_LUA,
                            4,
                            queue_key,
                            inflight_key,
                            leases_key,
                            owners_key,
                            f"{expires_at:.6f}",
                            worker_owner,
                        ),
                    )
                    if raw_res and len(raw_res) == 2:
                        return str(raw_res[1]), worker_owner

            if not hasattr(self._redis, "eval"):
                async with self._fallback_lock:
                    raw: str | None = None
                    if hasattr(self._redis, "rpop"):
                        raw = await cast(Awaitable[str | None], self._redis.rpop(queue_key))
                    elif hasattr(self._redis, "brpop"):
                        bres = await cast(
                            Awaitable[tuple[str, str] | None],
                            self._redis.brpop(
                                [queue_key],
                                timeout=max(1, int(timeout_seconds)),
                            ),
                        )
                        raw = bres[1] if bres else None
                    if raw:
                        parsed = json.loads(raw)
                        jid = str(parsed["job_id"])
                        if hasattr(self._redis, "hset") and hasattr(self._redis, "zadd"):
                            await cast(
                                Awaitable[int],
                                self._redis.hset(inflight_key, jid, raw),
                            )
                            await cast(
                                Awaitable[int],
                                self._redis.zadd(leases_key, {jid: expires_at}),
                            )
                            await cast(
                                Awaitable[int],
                                self._redis.hset(owners_key, jid, worker_owner),
                            )
                        return raw, worker_owner

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(0.2, remaining))

    async def _ack_queue(
        self,
        *,
        inflight_key: str,
        leases_key: str,
        owners_key: str,
        job_id: str,
        owner_id: str | None = None,
    ) -> bool:
        owner_arg = owner_id or ""
        if hasattr(self._redis, "eval"):
            with contextlib.suppress(NotImplementedError):
                res = await cast(
                    Awaitable[int],
                    self._redis.eval(
                        _ACK_PROCESSING_LUA,
                        3,
                        inflight_key,
                        leases_key,
                        owners_key,
                        job_id,
                        owner_arg,
                    ),
                )
                return bool(int(res))
        async with self._fallback_lock:
            if not hasattr(self._redis, "hdel"):
                return True
            if owner_arg and hasattr(self._redis, "hget"):
                cur = await cast(Awaitable[str | None], self._redis.hget(owners_key, job_id))
                if cur is not None and cur != owner_arg:
                    return False
            removed = int(await cast(Awaitable[int], self._redis.hdel(inflight_key, job_id)))
            if hasattr(self._redis, "zrem"):
                await cast(Awaitable[int], self._redis.zrem(leases_key, job_id))
            await cast(Awaitable[int], self._redis.hdel(owners_key, job_id))
            return removed > 0

    async def _requeue_claimed_queue(
        self,
        *,
        queue_key: str,
        inflight_key: str,
        leases_key: str,
        owners_key: str,
        job_id: str,
        owner_id: str | None = None,
    ) -> bool:
        owner_arg = owner_id or ""
        if hasattr(self._redis, "eval"):
            with contextlib.suppress(NotImplementedError):
                res = await cast(
                    Awaitable[int],
                    self._redis.eval(
                        _REQUEUE_CLAIMED_LUA,
                        4,
                        queue_key,
                        inflight_key,
                        leases_key,
                        owners_key,
                        job_id,
                        owner_arg,
                    ),
                )
                return bool(int(res))
        async with self._fallback_lock:
            if not hasattr(self._redis, "hget"):
                return False
            if owner_arg:
                cur = await cast(Awaitable[str | None], self._redis.hget(owners_key, job_id))
                if cur is not None and cur != owner_arg:
                    return False
            raw = await cast(Awaitable[str | None], self._redis.hget(inflight_key, job_id))
            await cast(Awaitable[int], self._redis.hdel(inflight_key, job_id))
            await cast(Awaitable[int], self._redis.zrem(leases_key, job_id))
            await cast(Awaitable[int], self._redis.hdel(owners_key, job_id))
            if raw:
                await cast(Awaitable[int], self._redis.lpush(queue_key, raw))
                return True
            return False

    async def _recover_queue_leases(
        self,
        *,
        queue_key: str,
        inflight_key: str,
        leases_key: str,
        owners_key: str,
        now_ts: float | None = None,
        limit: int = 50,
        attempts_key: str | None = None,
        dead_letter_key: str | None = None,
        max_attempts: int = DEFAULT_MAX_RECOVERY_ATTEMPTS,
    ) -> list[str]:
        ts = now_ts if now_ts is not None else time.time()
        recovered_ids: list[str] = []
        if hasattr(self._redis, "eval"):
            with contextlib.suppress(NotImplementedError):
                recovered = await cast(
                    Awaitable[list[str]],
                    self._redis.eval(
                        _RECOVER_EXPIRED_LEASES_LUA,
                        4,
                        queue_key,
                        inflight_key,
                        leases_key,
                        owners_key,
                        f"{ts:.6f}",
                        str(max(1, limit)),
                    ),
                )
                recovered_ids = [str(j) for j in (recovered or [])]
                return await self._apply_retry_ceiling(
                    recovered_ids=recovered_ids,
                    queue_key=queue_key,
                    attempts_key=attempts_key,
                    dead_letter_key=dead_letter_key,
                    max_attempts=max_attempts,
                )
        async with self._fallback_lock:
            if not hasattr(self._redis, "zrangebyscore"):
                return []
            expired = await cast(
                Awaitable[list[str]],
                self._redis.zrangebyscore(leases_key, "-inf", ts, start=0, num=limit),
            )
            for jid in expired:
                jid_str = str(jid)
                raw = await cast(Awaitable[str | None], self._redis.hget(inflight_key, jid_str))
                await cast(Awaitable[int], self._redis.zrem(leases_key, jid_str))
                await cast(Awaitable[int], self._redis.hdel(inflight_key, jid_str))
                await cast(Awaitable[int], self._redis.hdel(owners_key, jid_str))
                if raw:
                    if attempts_key and dead_letter_key and hasattr(self._redis, "hincrby"):
                        cnt = int(
                            await cast(
                                Awaitable[int], self._redis.hincrby(attempts_key, jid_str, 1)
                            )
                        )
                        if cnt > max_attempts:
                            await cast(
                                Awaitable[int], self._redis.lpush(dead_letter_key, raw)
                            )
                            continue
                    await cast(Awaitable[int], self._redis.lpush(queue_key, raw))
                    recovered_ids.append(jid_str)
            return recovered_ids

    async def _apply_retry_ceiling(
        self,
        *,
        recovered_ids: list[str],
        queue_key: str,
        attempts_key: str | None,
        dead_letter_key: str | None,
        max_attempts: int,
    ) -> list[str]:
        if not recovered_ids or not attempts_key or not dead_letter_key:
            return recovered_ids
        kept: list[str] = []
        for jid_str in recovered_ids:
            cnt = 1
            if hasattr(self._redis, "hincrby"):
                cnt = int(await cast(Awaitable[int], self._redis.hincrby(attempts_key, jid_str, 1)))
            if cnt > max_attempts and hasattr(self._redis, "lpop"):
                raw = await cast(Awaitable[str | None], self._redis.lpop(queue_key))
                if raw:
                    await cast(Awaitable[int], self._redis.lpush(dead_letter_key, raw))
            else:
                kept.append(jid_str)
        return kept

    async def claim_processing(
        self,
        *,
        timeout_seconds: float = 5.0,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        owner_id: str | None = None,
        now_ts: float | None = None,
    ) -> ClaimedProcessingTask | None:
        """Atomically claim a processing task with a worker lease (at-least-once)."""
        raw_claimed = await self._claim_raw_from_queue(
            queue_key=PROCESSING_QUEUE_KEY,
            inflight_key=PROCESSING_INFLIGHT_KEY,
            leases_key=PROCESSING_LEASES_KEY,
            owners_key=PROCESSING_OWNERS_KEY,
            timeout_seconds=timeout_seconds,
            lease_seconds=lease_seconds,
            owner_id=owner_id,
            now_ts=now_ts,
        )
        if raw_claimed is None:
            return None
        raw_json, worker_owner = raw_claimed
        return ClaimedProcessingTask(
            task=ProcessingTask.model_validate_json(raw_json),
            owner_id=worker_owner,
        )

    async def renew_processing_lease(
        self,
        job_id: str,
        *,
        owner_id: str,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        now_ts: float | None = None,
    ) -> bool:
        """Extend the lease for an in-flight job if still owned by owner_id."""
        ts = now_ts if now_ts is not None else time.time()
        expires_at = ts + max(1.0, float(lease_seconds))
        if hasattr(self._redis, "eval"):
            with contextlib.suppress(NotImplementedError):
                res = await cast(
                    Awaitable[int],
                    self._redis.eval(
                        _RENEW_LEASE_LUA,
                        2,
                        PROCESSING_LEASES_KEY,
                        PROCESSING_OWNERS_KEY,
                        job_id,
                        owner_id,
                        f"{expires_at:.6f}",
                    ),
                )
                return bool(int(res))
        async with self._fallback_lock:
            cur = await cast(
                Awaitable[str | None], self._redis.hget(PROCESSING_OWNERS_KEY, job_id)
            )
            if cur != owner_id:
                return False
            await cast(
                Awaitable[int], self._redis.zadd(PROCESSING_LEASES_KEY, {job_id: expires_at})
            )
            return True

    async def ack_processing(self, job_id: str, *, owner_id: str | None = None) -> bool:
        """Idempotently acknowledge terminal completion of a claimed job."""
        return await self._ack_queue(
            inflight_key=PROCESSING_INFLIGHT_KEY,
            leases_key=PROCESSING_LEASES_KEY,
            owners_key=PROCESSING_OWNERS_KEY,
            job_id=job_id,
            owner_id=owner_id,
        )

    async def requeue_claimed_processing(
        self,
        job_id: str,
        *,
        owner_id: str | None = None,
    ) -> bool:
        """Safely return a claimed job back to the pending queue (e.g., on graceful shutdown)."""
        return await self._requeue_claimed_queue(
            queue_key=PROCESSING_QUEUE_KEY,
            inflight_key=PROCESSING_INFLIGHT_KEY,
            leases_key=PROCESSING_LEASES_KEY,
            owners_key=PROCESSING_OWNERS_KEY,
            job_id=job_id,
            owner_id=owner_id,
        )

    async def recover_expired_processing_leases(
        self,
        *,
        now_ts: float | None = None,
        limit: int = 50,
        max_attempts: int = DEFAULT_MAX_RECOVERY_ATTEMPTS,
    ) -> list[str]:
        """Atomically requeue in-flight jobs whose worker leases have expired (with DLQ ceiling)."""
        return await self._recover_queue_leases(
            queue_key=PROCESSING_QUEUE_KEY,
            inflight_key=PROCESSING_INFLIGHT_KEY,
            leases_key=PROCESSING_LEASES_KEY,
            owners_key=PROCESSING_OWNERS_KEY,
            now_ts=now_ts,
            limit=limit,
            attempts_key=PROCESSING_ATTEMPTS_KEY,
            dead_letter_key=PROCESSING_DEAD_LETTER_KEY,
            max_attempts=max_attempts,
        )

    async def is_lease_owner(self, job_id: str, *, owner_id: str) -> bool:
        """Return True if owner_id still holds the active processing lease for job_id."""
        if not hasattr(self._redis, "hget"):
            return True
        cur = await cast(Awaitable[str | None], self._redis.hget(PROCESSING_OWNERS_KEY, job_id))
        return cur == owner_id

    async def mark_album_batch_sent(
        self, job_id: str, batch_index: int, *, ttl_seconds: int = 86_400
    ) -> None:
        """Record a sent album batch index so partial album recovery skips duplicates."""
        if hasattr(self._redis, "sadd"):
            key = f"{ALBUM_BATCH_KEY_PREFIX}{job_id}"
            await cast(Awaitable[int], self._redis.sadd(key, str(batch_index)))
            if hasattr(self._redis, "expire"):
                await self._redis.expire(key, ttl_seconds)

    async def is_album_batch_sent(self, job_id: str, batch_index: int) -> bool:
        """Return True if album batch_index was already sent for job_id."""
        if not hasattr(self._redis, "sismember"):
            return False
        return bool(
            await cast(
                Awaitable[int],
                self._redis.sismember(f"{ALBUM_BATCH_KEY_PREFIX}{job_id}", str(batch_index)),
            )
        )

    async def drain_pending_queues(self) -> tuple[int, int]:
        """Atomically drain pending queues and return (drained_pending, inflight_count)."""
        drained = 0
        for qkey in (DISCOVERY_QUEUE_KEY, BROWSER_DISCOVERY_QUEUE_KEY, PROCESSING_QUEUE_KEY):
            if hasattr(self._redis, "eval"):
                with contextlib.suppress(NotImplementedError):
                    n = await cast(
                        Awaitable[int],
                        self._redis.eval(
                            "local n = redis.call('LLEN', KEYS[1]); "
                            "redis.call('DEL', KEYS[1]); return n",
                            1,
                            qkey,
                        ),
                    )
                    drained += int(n or 0)
                    continue
            async with self._fallback_lock:
                if hasattr(self._redis, "rpop"):
                    while await cast(Awaitable[str | None], self._redis.rpop(qkey)) is not None:
                        drained += 1
                elif hasattr(self._redis, "llen") and hasattr(self._redis, "delete"):
                    qlen = int(await cast(Awaitable[int], self._redis.llen(qkey)))
                    if qlen > 0:
                        await self._redis.delete(qkey)
                        drained += qlen
        inflight = 0
        for ikey in (DISCOVERY_INFLIGHT_KEY, BROWSER_INFLIGHT_KEY, PROCESSING_INFLIGHT_KEY):
            if hasattr(self._redis, "hlen"):
                inflight += int(await cast(Awaitable[int], self._redis.hlen(ikey)))
        return drained, inflight

    async def mark_delivery_completed(self, job_id: str, *, ttl_seconds: int = 86_400) -> None:
        """Record idempotent delivery marker so crash-before-ACK skips duplicate send."""
        if hasattr(self._redis, "set"):
            await self._redis.set(f"{DELIVERY_DONE_KEY_PREFIX}{job_id}", "1", ex=ttl_seconds)

    async def is_delivery_completed(self, job_id: str) -> bool:
        """Return True if media for job_id was already delivered to Telegram."""
        if not hasattr(self._redis, "get"):
            return False
        return bool(await self._redis.get(f"{DELIVERY_DONE_KEY_PREFIX}{job_id}"))

    async def request_cancel(self, job_id: str, *, reason: str = "user") -> None:
        """Set cooperative cancellation flag for job_id ('1' or 'superseded')."""
        flag = "superseded" if reason == "superseded" else "1"
        await self._redis.set(self._cancel_key(job_id), flag, ex=7200)

    async def request_supersede(self, job_id: str) -> None:
        """Mark job_id as cancelled because the user sent a newer link."""
        await self.request_cancel(job_id, reason="superseded")

    async def get_cancel_reason(self, job_id: str) -> str | None:
        """Return 'superseded', 'user', or None for cancellation status."""
        val = await self._redis.get(self._cancel_key(job_id))
        if not val:
            return None
        return "superseded" if str(val) == "superseded" else "user"

    async def is_cancelled(self, job_id: str) -> bool:
        """Return True if cancellation was requested for job_id."""
        return bool(await self._redis.get(self._cancel_key(job_id)))

    async def record_runtime_startup(
        self,
        component: str,
        *,
        started_at: float | None = None,
    ) -> float:
        """Persist bot or worker startup timestamp in Redis as the recovery boundary."""
        ts = started_at if started_at is not None else time.time()
        await self._redis.set(f"{RUNTIME_STARTUP_KEY_PREFIX}{component}", f"{ts:.6f}")
        return ts

    async def get_runtime_startup(self, component: str) -> float | None:
        """Return the stored startup timestamp for a bot or worker component."""
        raw = await self._redis.get(f"{RUNTIME_STARTUP_KEY_PREFIX}{component}")
        if not raw:
            return None
        with contextlib.suppress(ValueError, TypeError):
            return float(raw)
        return None

    async def record_worker_heartbeat(self, component: str, *, ttl_seconds: int = 30) -> None:
        """Update short-lived worker active heartbeat timestamp in Redis."""
        await self._redis.set(
            f"{WORKER_HEARTBEAT_KEY_PREFIX}{component}",
            f"{time.time():.6f}",
            ex=ttl_seconds,
        )

    async def publish_progress(self, event: ProgressEvent) -> None:
        """Publish a progress update event and durably buffer terminal events for reconnects."""
        payload = event.model_dump_json()
        if event.completed:
            if hasattr(self._redis, "set"):
                with contextlib.suppress(Exception):
                    await self._redis.set(
                        f"{PROGRESS_TERMINAL_KEY_PREFIX}{event.job_id}",
                        payload,
                        ex=600,
                    )
            if hasattr(self._redis, "lpush"):
                with contextlib.suppress(Exception):
                    await cast(
                        Awaitable[int], self._redis.lpush(PROGRESS_TERMINAL_LIST_KEY, payload)
                    )
                    if hasattr(self._redis, "ltrim"):
                        await cast(
                            Awaitable[str],
                            self._redis.ltrim(
                                PROGRESS_TERMINAL_LIST_KEY, 0, PROGRESS_TERMINAL_MAX_LEN - 1
                            ),
                        )
                    if hasattr(self._redis, "expire"):
                        await self._redis.expire(PROGRESS_TERMINAL_LIST_KEY, 300)
        await self._redis.publish(PROGRESS_CHANNEL, payload)

    async def get_total_queue_depth(self) -> int:
        """Return total pending tasks across discovery, browser, and processing queues."""
        if not hasattr(self._redis, "llen"):
            return 0
        total = 0
        for key in (DISCOVERY_QUEUE_KEY, BROWSER_DISCOVERY_QUEUE_KEY, PROCESSING_QUEUE_KEY):
            total += int(await cast(Awaitable[int], self._redis.llen(key)))
        return total

    async def is_queue_overloaded(self, max_depth: int) -> bool:
        """Return True if global queued work meets or exceeds max_depth."""
        if max_depth <= 0 or not hasattr(self._redis, "llen"):
            return False
        return (await self.get_total_queue_depth()) >= max_depth

    async def check_user_rate_limit(
        self,
        *,
        user_id: int,
        max_requests: int,
        window_seconds: int,
    ) -> bool:
        """Enforce O(1) per-user request rate limit in Redis; return True if allowed."""
        if max_requests <= 0 or window_seconds <= 0 or not hasattr(self._redis, "incr"):
            return True
        key = f"{RATE_LIMIT_KEY_PREFIX}{user_id}"
        count = int(await cast(Awaitable[int], self._redis.incr(key)))
        if count == 1 and hasattr(self._redis, "expire"):
            await self._redis.expire(key, window_seconds)
        return count <= max_requests

    @staticmethod
    def _singleflight_key(url_hash: str, format_signature: str) -> str:
        return f"{SINGLEFLIGHT_KEY_PREFIX}{url_hash}:{format_signature}"

    async def acquire_singleflight_lock(
        self,
        *,
        url_hash: str,
        format_signature: str,
        owner_job_id: str,
        ttl_seconds: int = 120,
    ) -> bool:
        """Acquire a distributed single-flight download lock for (url_hash, format_signature)."""
        if not hasattr(self._redis, "set"):
            return True
        key = self._singleflight_key(url_hash, format_signature)
        try:
            acquired = await self._redis.set(key, owner_job_id, nx=True, ex=ttl_seconds)
        except TypeError:
            return True
        return bool(acquired)

    async def is_singleflight_locked(self, *, url_hash: str, format_signature: str) -> bool:
        """Return True if another worker currently holds the single-flight lock."""
        if not hasattr(self._redis, "get"):
            return False
        key = self._singleflight_key(url_hash, format_signature)
        return bool(await self._redis.get(key))

    async def release_singleflight_lock(
        self,
        *,
        url_hash: str,
        format_signature: str,
        owner_job_id: str,
    ) -> None:
        """Release the single-flight lock only if still owned by owner_job_id."""
        if not (hasattr(self._redis, "get") and hasattr(self._redis, "delete")):
            return
        key = self._singleflight_key(url_hash, format_signature)
        current = await self._redis.get(key)
        if current == owner_job_id:
            await self._redis.delete(key)

    @staticmethod
    def _discovery_cache_key(url_hash: str) -> str:
        return f"{DISCOVERY_CACHE_KEY_PREFIX}{url_hash}"

    @staticmethod
    def _redirect_cache_key(url_hash: str) -> str:
        return f"{REDIRECT_CACHE_KEY_PREFIX}{url_hash}"

    async def get_cached_redirect(self, url_hash: str) -> str | None:
        """Return cached resolved canonical URL for a shortened URL hash, if present."""
        if not hasattr(self._redis, "get"):
            return None
        raw = await self._redis.get(self._redirect_cache_key(url_hash))
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        if isinstance(raw, str) and raw.startswith(("http://", "https://")):
            return raw
        return None

    async def set_cached_redirect(
        self,
        url_hash: str,
        resolved_url: str,
        *,
        ttl_seconds: int = 3600,
    ) -> None:
        """Cache resolved canonical redirect URL in Redis to eliminate repeat redirect hops."""
        if ttl_seconds <= 0 or not hasattr(self._redis, "set"):
            return
        with contextlib.suppress(TypeError):
            await self._redis.set(
                self._redirect_cache_key(url_hash),
                resolved_url,
                ex=ttl_seconds,
            )

    async def get_cached_discovery(self, url_hash: str) -> DiscoveryResult | None:
        """Return a short-lived cached DiscoveryResult from Redis if present and valid."""
        if not hasattr(self._redis, "get"):
            return None
        raw = await self._redis.get(self._discovery_cache_key(url_hash))
        if not raw or not isinstance(raw, (str, bytes)):
            return None
        with contextlib.suppress(ValueError, TypeError):
            return DiscoveryResult.model_validate_json(raw)
        return None

    async def set_cached_discovery(
        self,
        url_hash: str,
        result: DiscoveryResult,
        *,
        ttl_seconds: int = 900,
    ) -> None:
        """Cache DiscoveryResult in Redis for fast repeat URL discovery (<10ms)."""
        if ttl_seconds <= 0 or not hasattr(self._redis, "set"):
            return
        with contextlib.suppress(TypeError):
            await self._redis.set(
                self._discovery_cache_key(url_hash),
                result.model_dump_json(),
                ex=ttl_seconds,
            )

    async def purge_job_artifacts(
        self,
        *,
        job_id: str,
        url_hash: str | None = None,
        format_signatures: tuple[str, ...] = (),
        keep_cancel_flag: bool = False,
        keep_discovery_cache: bool = False,
    ) -> None:
        """Immediately purge Redis job state, callback tokens, and optional cache keys."""
        keys_to_delete: list[str] = [] if keep_cancel_flag else [self._cancel_key(job_id)]

        token_set_key = f"cb_job:{job_id}"
        if hasattr(self._redis, "smembers"):
            with contextlib.suppress(Exception):
                tokens = await cast(Awaitable[set[str]], self._redis.smembers(token_set_key))
                for tok in tokens:
                    keys_to_delete.append(f"cb:{tok}")
                    keys_to_delete.append(f"lock:cb:{tok}")
        keys_to_delete.append(token_set_key)

        if url_hash:
            if not keep_discovery_cache:
                keys_to_delete.append(self._discovery_cache_key(url_hash))
                keys_to_delete.append(self._redirect_cache_key(url_hash))
            all_sigs = {
                *format_signatures,
                "mp4_2160p",
                "mp4_1440p",
                "mp4_1080p",
                "mp4_720p",
                "mp4_480p",
                "mp4_360p",
                "mp4_240p",
                "mp3_audio",
                "m4a_audio",
                "voice_opus",
                "image_best",
                "auto_720p_50mb",
                "best_hd",
            }
            for sig in all_sigs:
                keys_to_delete.append(f"cache:fileid:{url_hash}:{sig}")
                keys_to_delete.append(self._singleflight_key(url_hash, sig))

            scan_fn = getattr(self._redis, "scan_iter", None)
            if callable(scan_fn):
                for pattern in (
                    f"cache:fileid:{url_hash}:*",
                    f"{SINGLEFLIGHT_KEY_PREFIX}{url_hash}:*",
                ):
                    with contextlib.suppress(Exception):
                        async for matched_key in scan_fn(match=pattern):
                            keys_to_delete.append(str(matched_key))

        if hasattr(self._redis, "delete"):
            unique_keys = list(dict.fromkeys(keys_to_delete))
            for k in unique_keys:
                with contextlib.suppress(Exception):
                    await self._redis.delete(k)

    async def purge_stale_cache_keys(self) -> int:
        """Remove any leftover discovery, redirect, or file_id cache keys from Redis."""
        scan_fn = getattr(self._redis, "scan_iter", None)
        if not callable(scan_fn) or not hasattr(self._redis, "delete"):
            return 0
        removed = 0
        for pattern in (
            f"{DISCOVERY_CACHE_KEY_PREFIX}*",
            f"{REDIRECT_CACHE_KEY_PREFIX}*",
            "cache:fileid:*",
        ):
            with contextlib.suppress(Exception):
                async for key in scan_fn(match=pattern):
                    await self._redis.delete(str(key))
                    removed += 1
        return removed
