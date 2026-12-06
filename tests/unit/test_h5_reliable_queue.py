"""Regression tests for H5: Reliable Redis queue with leases, crash recovery, and idempotency."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.contracts.media import MediaFormat, OutputKind
from core.queue.job_queue import (
    PROCESSING_INFLIGHT_KEY,
    PROCESSING_LEASES_KEY,
    PROCESSING_OWNERS_KEY,
    PROCESSING_QUEUE_KEY,
    ProcessingTask,
    RedisJobQueue,
)
from workers.processing_worker import process_media_task


class _InMemoryReliableRedis:
    """In-memory async Redis fake supporting list, hash, set, zset, and key ops (no eval)."""

    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.sets: dict[str, set[str]] = {}
        self.kv: dict[str, str] = {}
        self.published: list[tuple[str, str]] = []

    async def lpush(self, key: str, *values: str) -> int:
        lst = self.lists.setdefault(key, [])
        for v in values:
            lst.insert(0, v)
        return len(lst)

    async def rpop(self, key: str) -> str | None:
        lst = self.lists.get(key, [])
        return lst.pop() if lst else None

    async def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))

    async def hset(self, key: str, field: str, value: str) -> int:
        h = self.hashes.setdefault(key, {})
        is_new = field not in h
        h[field] = value
        return 1 if is_new else 0

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def hdel(self, key: str, *fields: str) -> int:
        h = self.hashes.get(key, {})
        removed = 0
        for f in fields:
            if f in h:
                del h[f]
                removed += 1
        return removed

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        z = self.zsets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            if member not in z:
                added += 1
            z[member] = float(score)
        return added

    async def zrem(self, key: str, *members: str) -> int:
        z = self.zsets.get(key, {})
        removed = 0
        for m in members:
            if m in z:
                del z[m]
                removed += 1
        return removed

    async def zrangebyscore(
        self,
        key: str,
        min_score: float | str,
        max_score: float | str,
        start: int = 0,
        num: int = 50,
    ) -> list[str]:
        z = self.zsets.get(key, {})
        lo = float("-inf") if min_score == "-inf" else float(min_score)
        hi = float("inf") if max_score == "+inf" else float(max_score)
        items = sorted(((s, m) for m, s in z.items() if lo <= s <= hi), key=lambda x: x[0])
        return [m for _, m in items[start : start + num]]

    async def scard(self, key: str) -> int:
        return len(self.sets.get(key, set()))

    async def sadd(self, key: str, *members: str) -> int:
        s = self.sets.setdefault(key, set())
        before = len(s)
        s.update(members)
        return len(s) - before

    async def srem(self, key: str, *members: str) -> int:
        s = self.sets.get(key, set())
        removed = 0
        for m in members:
            if m in s:
                s.remove(m)
                removed += 1
        return removed

    async def smembers(self, key: str) -> set[str]:
        return set(self.sets.get(key, set()))

    async def expire(self, key: str, seconds: int) -> bool:
        _ = (key, seconds)
        return True

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        _ = ex
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                deleted += 1
        return deleted

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1


def _sample_task(job_id: str = "job-h5-1", user_id: int = 42) -> ProcessingTask:
    return ProcessingTask(
        job_id=job_id,
        user_id=user_id,
        chat_id=user_id,
        status_message_id=100,
        item_index=0,
        format_signature="mp4_720p",
        direct_mode=True,
        source_url="https://example.com/video.mp4",
        url_hash="hash123",
    )


@pytest.mark.asyncio
async def test_claim_ack_duplicate_ack_and_owner_isolation() -> None:
    redis = _InMemoryReliableRedis()
    queue = RedisJobQueue(redis)  # type: ignore[arg-type]
    task = _sample_task()
    await queue.enqueue_processing(task)

    claimed = await queue.claim_processing(
        timeout_seconds=0.1, lease_seconds=30.0, owner_id="w1", now_ts=1000.0
    )
    assert claimed is not None
    assert claimed.task.job_id == task.job_id
    assert claimed.owner_id == "w1"
    assert await redis.llen(PROCESSING_QUEUE_KEY) == 0
    assert await redis.hget(PROCESSING_INFLIGHT_KEY, task.job_id) is not None
    assert await redis.hget(PROCESSING_OWNERS_KEY, task.job_id) == "w1"

    # Wrong owner cannot ack, renew, or requeue
    assert await queue.ack_processing(task.job_id, owner_id="w2") is False
    assert (
        await queue.renew_processing_lease(task.job_id, owner_id="w2", lease_seconds=30.0)
        is False
    )
    assert await queue.requeue_claimed_processing(task.job_id, owner_id="w2") is False

    # Right owner renews and acks; duplicate ack is idempotent
    assert (
        await queue.renew_processing_lease(
            task.job_id, owner_id="w1", lease_seconds=60.0, now_ts=1010.0
        )
        is True
    )
    assert await queue.ack_processing(task.job_id, owner_id="w1") is True
    assert await queue.ack_processing(task.job_id, owner_id="w1") is False
    assert await redis.hget(PROCESSING_INFLIGHT_KEY, task.job_id) is None
    assert await redis.zrangebyscore(PROCESSING_LEASES_KEY, "-inf", "+inf") == []


@pytest.mark.asyncio
async def test_worker_crash_recovery_concurrent_claims_and_user_slot_cleanup() -> None:
    redis = _InMemoryReliableRedis()
    queue = RedisJobQueue(redis)  # type: ignore[arg-type]
    task = _sample_task("job-crash-1", user_id=77)

    assert await queue.try_acquire_user_slot(user_id=77, job_id=task.job_id, max_concurrent=1)
    await queue.enqueue_processing(task)

    # Concurrent workers race to claim 1 job -> only 1 succeeds
    c1, c2 = await asyncio.gather(
        queue.claim_processing(
            timeout_seconds=0.05, lease_seconds=10.0, owner_id="w1", now_ts=100.0
        ),
        queue.claim_processing(
            timeout_seconds=0.05, lease_seconds=10.0, owner_id="w2", now_ts=100.0
        ),
    )
    winners = [c for c in (c1, c2) if c is not None]
    assert len(winners) == 1

    # Simulate worker crash before ACK: before lease expiry, recovery does nothing
    assert await queue.recover_expired_processing_leases(now_ts=105.0) == []
    # User slot is still held while in-flight
    assert not await queue.try_acquire_user_slot(user_id=77, job_id="other-job", max_concurrent=1)

    # After lease expires (115.0 > 110.0), expired job is recovered back to pending queue
    recovered = await queue.recover_expired_processing_leases(now_ts=115.0)
    assert recovered == [task.job_id]
    assert await redis.llen(PROCESSING_QUEUE_KEY) == 1

    # Recovering worker claims it, completes, releases user slot, and ACKs
    c3 = await queue.claim_processing(
        timeout_seconds=0.05, lease_seconds=30.0, owner_id="w3", now_ts=116.0
    )
    assert c3 is not None
    assert c3.task.job_id == task.job_id
    await queue.release_user_slot(user_id=77, job_id=task.job_id)
    assert await queue.ack_processing(task.job_id, owner_id="w3") is True
    assert await queue.try_acquire_user_slot(user_id=77, job_id="next-job", max_concurrent=1)


@pytest.mark.asyncio
async def test_graceful_shutdown_requeues_claimed_job_without_loss() -> None:
    redis = _InMemoryReliableRedis()
    queue = RedisJobQueue(redis)  # type: ignore[arg-type]
    task = _sample_task("job-shutdown-1", user_id=88)
    await queue.enqueue_processing(task)

    claimed = await queue.claim_processing(timeout_seconds=0.05, owner_id="w-stop")
    assert claimed is not None
    assert await redis.llen(PROCESSING_QUEUE_KEY) == 0

    assert await queue.requeue_claimed_processing(task.job_id, owner_id="w-stop") is True
    assert await redis.llen(PROCESSING_QUEUE_KEY) == 1
    assert await redis.hget(PROCESSING_INFLIGHT_KEY, task.job_id) is None


@pytest.mark.asyncio
async def test_idempotent_delivery_prevents_duplicate_telegram_send_after_crash(
    tmp_path: Path,
) -> None:
    redis = _InMemoryReliableRedis()
    queue = RedisJobQueue(redis)  # type: ignore[arg-type]
    task = _sample_task("11111111-1111-4111-8111-111111111111", user_id=99)
    await queue.try_acquire_user_slot(user_id=99, job_id=task.job_id, max_concurrent=1)

    # Simulate crash after Telegram delivery succeeded (marker set) but before ACK
    await queue.mark_delivery_completed(task.job_id)

    delivery_router = MagicMock()
    delivery_router.deliver_file = AsyncMock()
    registry = MagicMock()
    processor = MagicMock()
    job_repo = MagicMock()
    job_repo.purge_job_permanently = AsyncMock()

    await process_media_task(
        task,
        job_repo=job_repo,
        queue=queue,
        registry=registry,
        processor=processor,
        delivery_router=delivery_router,
        temp_root=tmp_path,
        max_file_size_bytes=10_000_000,
    )

    delivery_router.deliver_file.assert_not_awaited()
    assert await queue.list_active_user_jobs(user_id=99) == []
    _ = (MediaFormat, OutputKind, SimpleNamespace)
