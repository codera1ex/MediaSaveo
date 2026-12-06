"""Regression tests for M11-M15: circuit breaker, provider disable, metrics, upsert, cache."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.cache.media_cache import TwoTierMediaCache
from core.contracts.media import DiscoveryCountKind, DiscoveryResult, MediaItem
from core.errors.taxonomy import ErrorCode, MediaSaveoError
from core.providers.compatibility_registry import CompatibilityRegistry, ProviderEntry
from core.providers.registry import ProviderRegistry
from core.queue.circuit_breaker import ProviderCircuitBreaker
from core.queue.metrics import read_pipeline_metrics_24h, record_pipeline_outcome
from database.models import User
from database.repositories.user_repo import UserRepository


@pytest.mark.asyncio
async def test_m11_m12_registry_enforces_circuit_breaker_and_disabled_status() -> None:
    adapter = MagicMock()
    adapter.provider_id = "ytdlp"
    adapter.can_handle.return_value = True
    adapter.discover = AsyncMock(
        side_effect=MediaSaveoError(ErrorCode.SOURCE_UNAVAILABLE, "upstream down")
    )

    cb = ProviderCircuitBreaker(failure_threshold=2, cooldown_seconds=120.0)
    compat = CompatibilityRegistry(
        entries={
            "ytdlp": ProviderEntry(
                provider_id="ytdlp",
                display_name="yt-dlp",
                tier="tier1",
                status="verified",
                domains=("youtube.com",),
            )
        }
    )
    registry = ProviderRegistry([adapter], circuit_breaker=cb, compat_registry=compat)

    # 1. Two failures trip circuit open
    with pytest.raises(MediaSaveoError):
        await registry.discover_with_fallback("https://youtube.com/watch?v=1")
    with pytest.raises(MediaSaveoError):
        await registry.discover_with_fallback("https://youtube.com/watch?v=2")
    assert not cb.allow_request("ytdlp")

    with pytest.raises(MediaSaveoError) as exc_info:
        registry.resolve("https://youtube.com/watch?v=3")
    assert exc_info.value.code == ErrorCode.SOURCE_UNAVAILABLE

    # Resetting breaker restores availability
    cb.reset("ytdlp")
    assert registry.resolve("https://youtube.com/watch?v=3") is adapter

    # 2. Disabling provider in compat_registry blocks resolve() and discover_with_fallback()
    compat.set_status("ytdlp", "disabled")
    with pytest.raises(MediaSaveoError) as exc_info2:
        registry.resolve("https://youtube.com/watch?v=4")
    assert exc_info2.value.code == ErrorCode.SOURCE_UNAVAILABLE

    compat.set_status("ytdlp", "verified")
    adapter.discover = AsyncMock(
        return_value=DiscoveryResult(
            provider_id="ytdlp",
            normalized_url="https://youtube.com/watch?v=5",
            url_hash="a" * 64,
            count_kind=DiscoveryCountKind.SINGLE,
            items=[
                MediaItem(
                    item_index=0,
                    title="Video",
                    source_url="https://youtube.com/watch?v=5",
                    formats=[],
                )
            ],
            total_available_count=1,
        )
    )
    res = await registry.discover_with_fallback("https://youtube.com/watch?v=5")
    assert res.provider_id == "ytdlp"


@pytest.mark.asyncio
async def test_m13_pipeline_metrics_track_direct_mode_24h() -> None:
    hashes: dict[str, dict[str, str]] = {}

    class _FakeRedis:
        async def hincrby(self, key: str, field: str, amount: int) -> int:
            h = hashes.setdefault(key, {})
            val = int(h.get(field, "0")) + amount
            h[field] = str(val)
            return val

        async def hgetall(self, key: str) -> dict[str, str]:
            return dict(hashes.get(key, {}))

        async def expire(self, _key: str, _ttl: int) -> bool:
            return True

    redis = _FakeRedis()
    await record_pipeline_outcome(
        redis,  # type: ignore[arg-type]
        completed=True,
        direct_mode=True,
        job_id="j-direct-1",
    )
    metrics = await read_pipeline_metrics_24h(redis)  # type: ignore[arg-type]
    assert metrics["total_jobs_24h"] == 1
    assert metrics["completed_jobs_24h"] == 1
    assert metrics["direct_jobs_24h"] == 1


@pytest.mark.asyncio
async def test_m14_upsert_user_track_new_uses_atomic_on_conflict() -> None:
    user_obj = User(telegram_user_id=777001, username="alice", referral_code="ref_1234")
    executed_sql: list[str] = []

    class _FakeSession:
        def __init__(self, *, is_insert: bool) -> None:
            self._is_insert = is_insert
            self.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        async def __aenter__(self) -> "_FakeSession":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def execute(self, stmt: object) -> SimpleNamespace:
            sql_text = str(stmt)
            executed_sql.append(sql_text)
            if "ON CONFLICT" in sql_text.upper():
                val = 777001 if self._is_insert else None
                return SimpleNamespace(scalar_one_or_none=lambda v=val: v)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        async def commit(self) -> None:
            return None

        async def get(self, _model: object, _pk: int) -> User:
            return user_obj

        async def refresh(self, _obj: object) -> None:
            return None

    # 1st call: insert succeeds -> created=True
    repo1 = UserRepository(lambda: _FakeSession(is_insert=True))  # type: ignore[arg-type]
    u1, created1 = await repo1.upsert_user_track_new(777001, username="alice")
    assert u1.telegram_user_id == 777001
    assert created1 is True
    assert any("ON CONFLICT" in s.upper() for s in executed_sql)

    # 2nd call: conflict -> returns created=False and runs UPDATE
    executed_sql.clear()
    repo2 = UserRepository(lambda: _FakeSession(is_insert=False))  # type: ignore[arg-type]
    u2, created2 = await repo2.upsert_user_track_new(777001, username="alice")
    assert u2.telegram_user_id == 777001
    assert created2 is False
    assert any("UPDATE" in s.upper() for s in executed_sql)


@pytest.mark.asyncio
async def test_m15_two_tier_media_cache_returns_l1_entry() -> None:
    payload = json.dumps(
        {
            "telegram_file_id": "BAACAg_123",
            "telegram_file_unique_id": "uniq123",
            "media_type": "video",
            "file_size_bytes": 1024,
            "duration_seconds": 10,
        }
    )
    redis = MagicMock()
    redis.get = AsyncMock(return_value=payload)
    cache = TwoTierMediaCache(redis_client=redis, repo=None)
    got = await cache.get(url_hash="uh1", format_signature="mp4_720p")
    assert got is not None
    assert got.telegram_file_id == "BAACAg_123"
