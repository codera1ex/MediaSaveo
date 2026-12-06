"""Unit tests for Redis 24h pipeline metrics, Failure details panel, and Queue panel."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery, Message

from bot.handlers.admin import handle_admin_callback, handle_admin_stats
from core.queue.job_queue import (
    BROWSER_DISCOVERY_QUEUE_KEY,
    DISCOVERY_QUEUE_KEY,
    PROCESSING_QUEUE_KEY,
)
from core.queue.metrics import (
    clear_recent_failures,
    read_pipeline_metrics_24h,
    read_recent_failures,
    record_pipeline_outcome,
)


class _FakeRedisMetrics:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, int]] = {}
        self.lists: dict[str, list[str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.kv: dict[str, str] = {}

    async def ping(self) -> bool:
        return True

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def hincrby(self, key: str, field: str, amount: int = 1) -> int:
        bucket = self.hashes.setdefault(key, {})
        bucket[field] = bucket.get(field, 0) + amount
        return bucket[field]

    async def hgetall(self, key: str) -> dict[str, int]:
        return dict(self.hashes.get(key, {}))

    async def lpush(self, key: str, value: str) -> int:
        lst = self.lists.setdefault(key, [])
        lst.insert(0, value)
        return len(lst)

    async def ltrim(self, key: str, start: int, end: int) -> bool:
        lst = self.lists.get(key, [])
        self.lists[key] = lst[start : end + 1]
        return True

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        lst = self.lists.get(key, [])
        return lst[start : end + 1]

    async def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.lists:
                del self.lists[key]
                removed += 1
            if key in self.kv:
                del self.kv[key]
                removed += 1
        return removed

    async def expire(self, key: str, ttl: int) -> bool:
        _ = (key, ttl)
        return True

    async def scan_iter(self, match: str | None = None, count: int = 100):
        _ = count
        prefix = (match or "").rstrip("*")
        for key in list(self.sets.keys()):
            if not prefix or key.startswith(prefix):
                yield key

    async def scard(self, key: str) -> int:
        return len(self.sets.get(key, set()))


@pytest.mark.asyncio
async def test_admin_pipeline_counts_and_failures_survive_zero_retention_db_purge() -> None:
    redis = _FakeRedisMetrics()
    redis.sets["active_jobs:user:42"] = {"j_active_1"}
    redis.lists[DISCOVERY_QUEUE_KEY] = ["d1", "d2"]
    redis.lists[BROWSER_DISCOVERY_QUEUE_KEY] = ["b1"]
    redis.lists[PROCESSING_QUEUE_KEY] = ["p1", "p2", "p3"]

    await record_pipeline_outcome(redis, completed=True, cache_hit=True, job_id="j1", user_id=1)  # type: ignore[arg-type]
    await record_pipeline_outcome(redis, completed=True, cache_hit=False, job_id="j2", user_id=2)  # type: ignore[arg-type]
    await record_pipeline_outcome(
        redis,  # type: ignore[arg-type]
        completed=False,
        job_id="j3",
        user_id=3,
        provider_id="terabox",
        error_code="ACCESS_RESTRICTED",
        error_message="Private link blocked",
        url="https://terabox.com/s/secret?token=abc",
    )

    metrics = await read_pipeline_metrics_24h(redis)  # type: ignore[arg-type]
    assert metrics["total_jobs_24h"] == 3
    assert metrics["completed_jobs_24h"] == 2
    assert metrics["failed_jobs_24h"] == 1
    assert metrics["cache_hits_24h"] == 1

    # DB returns 0 because zero-retention purge deleted Job rows
    admin_repo = MagicMock()
    admin_repo.get_stats_24h = AsyncMock(
        return_value={
            "total_users": 5,
            "dau_24h": 2,
            "total_groups": 1,
            "active_groups_24h": 1,
            "total_group_downloads": 1,
            "today_group_downloads": 1,
            "total_jobs_24h": 0,
            "completed_jobs_24h": 0,
            "cache_hits_24h": 0,
            "failed_jobs_24h": 0,
            "active_jobs": 0,
            "cached_entries": 10,
        }
    )
    admin_repo.list_recent_errors = AsyncMock(return_value=[])
    admin_repo.list_active_jobs = AsyncMock(return_value=[])
    admin_repo.list_failed_jobs = AsyncMock(return_value=[])
    admin_repo.clear_failed_jobs = AsyncMock(return_value=0)
    admin_repo.record_audit_log = AsyncMock()

    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=111)
    msg.bot = None
    msg.answer = AsyncMock()
    msg.edit_text = AsyncMock()

    await handle_admin_stats(
        msg,
        admin_repo=admin_repo,
        redis_client=redis,  # type: ignore[arg-type]
    )
    card = msg.answer.call_args.args[0]
    assert "Jobs (24h): <b>3</b> · Done: <b>2</b> · Failed: <b>1</b> (33.3%)" in card
    assert "Cache Hits: <b>1</b> · Active: <b>1</b>" in card
    assert "ACCESS_RESTRICTED" in card

    # Failures button renders Redis failure details with redacted URL
    cb = MagicMock(spec=CallbackQuery)
    cb.from_user = SimpleNamespace(id=111)
    cb.message = msg
    cb.answer = AsyncMock()
    cb.data = "adm:failures"
    await handle_admin_callback(cb, admin_repo=admin_repo, redis_client=redis)  # type: ignore[arg-type]
    fail_card = msg.edit_text.call_args.args[0]
    assert "ACCESS_RESTRICTED" in fail_card
    assert "Private link blocked" in fail_card
    assert "token=abc" not in fail_card

    # Queue panel shows all 3 Redis queues + active Redis slots, and Drain Queues clears them
    cb.data = "adm:queue"
    await handle_admin_callback(cb, admin_repo=admin_repo, redis_client=redis)  # type: ignore[arg-type]
    q_card = msg.edit_text.call_args.args[0]
    assert "disc=<b>2</b> · browser=<b>1</b> · proc=<b>3</b>" in q_card
    assert "Redis Slots=<b>1</b>" in q_card

    cb.data = "adm:drain_queues"
    await handle_admin_callback(cb, admin_repo=admin_repo, redis_client=redis)  # type: ignore[arg-type]
    assert "Drained <b>6</b> pending queued task(s)" in msg.edit_text.call_args.args[0]
    assert await redis.llen(PROCESSING_QUEUE_KEY) == 0

    # Clear failed clears Redis failure log too
    assert len(await read_recent_failures(redis)) == 1  # type: ignore[arg-type]
    cb.data = "adm:clear_failed"
    await handle_admin_callback(cb, admin_repo=admin_repo, redis_client=redis)  # type: ignore[arg-type]
    assert await clear_recent_failures(redis) == 0  # type: ignore[arg-type]
