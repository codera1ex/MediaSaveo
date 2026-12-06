"""Regression tests for M5-M10: album fallback, force-join, flood/net retry, replay, reaper."""

import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter

from bot.main import _replay_missed_terminal_events
from bot.services.delivery_transport import AiogramDeliveryTransport
from bot.services.force_join import ForceJoinService
from bot.services.telegram_retry import clear_flood_cooldowns, send_with_flood_guard
from core.contracts.media import OutputKind, ProcessedOutput
from core.delivery.auto_delete import AutoDeleteEntry
from core.queue.job_queue import ProgressEvent, RedisJobQueue
from workers.cleanup_worker import process_due_autodeletes, reap_orphaned_workspaces


@pytest.mark.asyncio
async def test_m5_album_delivery_falls_back_to_document_for_oversized_or_non_photo(
    tmp_path: Path,
) -> None:
    p1 = tmp_path / "pic1.jpg"
    p2 = tmp_path / "pic2.png"
    p3 = tmp_path / "anim.gif"  # unsupported by InputMediaPhoto
    p1.write_bytes(b"jpg-bytes")
    p2.write_bytes(b"png-bytes")
    p3.write_bytes(b"gif-bytes")

    bot = MagicMock()
    bot.send_media_group = AsyncMock(return_value=[SimpleNamespace(message_id=101)])
    bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=102))

    transport = AiogramDeliveryTransport(bot)
    out = ProcessedOutput(
        file_path=p1,
        extra_file_paths=[p2, p3],
        output_kind=OutputKind.ALBUM,
        file_size_bytes=27,
    )
    await transport.send_output_bot_api(chat_id=1, output=out, caption="Album")
    bot.send_media_group.assert_awaited_once()
    bot.send_document.assert_awaited_once()
    assert transport.pop_last_message_ids() == (101, 102)


@pytest.mark.asyncio
async def test_m6_force_join_does_not_cache_retry_after_or_network_error() -> None:
    redis = MagicMock()
    redis.get = AsyncMock(return_value=None)
    redis.set = AsyncMock()
    svc = ForceJoinService(channel_id="-100123", redis_client=redis)

    bot = MagicMock()
    bot.get_chat_member = AsyncMock(
        side_effect=TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=5)
    )
    assert await svc.check_membership(bot, 99) is False
    redis.set.assert_not_awaited()

    bot.get_chat_member = AsyncMock(
        side_effect=TelegramNetworkError(method=MagicMock(), message="Timeout")
    )
    assert await svc.check_membership(bot, 99) is False
    redis.set.assert_not_awaited()


@pytest.mark.asyncio
async def test_m7_send_with_flood_guard_retries_and_survives_network_errors() -> None:
    clear_flood_cooldowns()
    calls = 0

    async def _flaky() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TelegramNetworkError(method=MagicMock(), message="reset")
        return "ok"

    res = await send_with_flood_guard(_flaky, scope="test_net", chat_id=1)
    assert res == "ok"
    assert calls == 2

    async def _always_down() -> str:
        raise TelegramNetworkError(method=MagicMock(), message="down")

    assert await send_with_flood_guard(_always_down, scope="test_down", chat_id=2) is None


@pytest.mark.asyncio
async def test_m8_terminal_progress_event_replayed_on_reconnect() -> None:
    stored: list[str] = []

    class _FakeRedis:
        async def lpush(self, _k: str, v: str) -> int:
            stored.insert(0, v)
            return len(stored)

        async def ltrim(self, _k: str, start: int, end: int) -> str:
            _ = (start, end)
            return "OK"

        async def expire(self, _k: str, _ttl: int) -> bool:
            return True

        async def publish(self, _ch: str, _v: str) -> int:
            return 1

        async def lrange(self, _k: str, start: int, end: int) -> list[str]:
            return stored[start : end + 1]

    redis = _FakeRedis()
    queue = RedisJobQueue(redis)  # type: ignore[arg-type]
    ev = ProgressEvent(
        job_id="j-replay-1",
        chat_id=10,
        message_id=20,
        stage="Completed",
        completed=True,
    )
    await queue.publish_progress(ev)

    bot = MagicMock()
    bot.delete_message = AsyncMock()
    handled: set[str] = set()
    await _replay_missed_terminal_events(
        bot=bot, redis_client=redis, handled_jobs=handled  # type: ignore[arg-type]
    )
    # Second replay is idempotent
    await _replay_missed_terminal_events(
        bot=bot, redis_client=redis, handled_jobs=handled  # type: ignore[arg-type]
    )
    bot.delete_message.assert_awaited_once_with(chat_id=10, message_id=20)


@pytest.mark.asyncio
async def test_m9_autodelete_reschedules_on_transient_network_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = AutoDeleteEntry(chat_id=11, message_id=22, delete_at=time.time() - 5)
    monkeypatch.setattr(
        "workers.cleanup_worker.pop_due_autodeletes",
        AsyncMock(return_value=[entry]),
    )
    sched_mock = AsyncMock()
    monkeypatch.setattr("workers.cleanup_worker.schedule_message_autodelete", sched_mock)

    bot = MagicMock()
    bot.delete_message = AsyncMock(
        side_effect=TelegramNetworkError(method=MagicMock(), message="net")
    )
    deleted = await process_due_autodeletes(bot, MagicMock())
    assert deleted == 0
    sched_mock.assert_awaited_once()
    assert sched_mock.call_args.kwargs["chat_id"] == 11
    assert sched_mock.call_args.kwargs["message_id"] == 22


def test_m10_reaper_skips_active_leased_workspaces(tmp_path: Path) -> None:
    active_dir = tmp_path / "active-job-1"
    orphan_dir = tmp_path / "orphan-job-2"
    active_dir.mkdir()
    orphan_dir.mkdir()
    old_ts = time.time() - 7200
    os.utime(active_dir, (old_ts, old_ts))
    os.utime(orphan_dir, (old_ts, old_ts))

    removed = reap_orphaned_workspaces(
        tmp_path,
        ttl_seconds=3600,
        active_job_ids={"active-job-1"},
    )
    assert removed == 1
    assert active_dir.exists()
    assert not orphan_dir.exists()
