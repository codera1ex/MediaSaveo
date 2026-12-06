"""Regression tests for M1-M4: atomic user slots, shutdown terminal state, direct-mode status."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from core.queue.job_queue import ProcessingTask, RedisJobQueue
from workers.processing_worker import process_media_task


@pytest.mark.asyncio
async def test_m1_try_acquire_user_slot_uses_atomic_lua_when_eval_present() -> None:
    store: set[str] = set()

    async def _fake_eval(script: str, numkeys: int, *args: str) -> int:
        _ = (script, numkeys)
        _key, max_c, job_id, _ttl = args
        if len(store) >= int(max_c):
            return 0
        store.add(job_id)
        return 1

    redis = MagicMock()
    redis.eval = AsyncMock(side_effect=_fake_eval)
    queue = RedisJobQueue(redis)

    results = await asyncio.gather(
        queue.try_acquire_user_slot(user_id=10, job_id="j1", max_concurrent=2),
        queue.try_acquire_user_slot(user_id=10, job_id="j2", max_concurrent=2),
        queue.try_acquire_user_slot(user_id=10, job_id="j3", max_concurrent=2),
    )
    assert results.count(True) == 2
    assert results.count(False) == 1
    assert redis.eval.await_count == 3


@pytest.mark.asyncio
async def test_m3_shutdown_cancellation_emits_terminal_cancelled_and_releases_slot(
    tmp_path: Path,
) -> None:
    jid = str(uuid4())
    task = ProcessingTask(
        job_id=jid,
        user_id=55,
        chat_id=55,
        status_message_id=90,
        item_index=0,
        format_signature="mp4_720p",
        direct_mode=True,
        source_url="https://example.com/video.mp4",
        url_hash="h55",
    )

    published: list[object] = []

    async def _slow_cancelled_download(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise asyncio.CancelledError

    adapter = MagicMock()
    adapter.provider_id = "ytdlp"
    adapter.download = AsyncMock(side_effect=_slow_cancelled_download)
    registry = MagicMock()
    registry.get_by_id.return_value = adapter
    registry.resolve.return_value = adapter

    queue = MagicMock()
    queue.is_cancelled = AsyncMock(return_value=False)
    queue.is_delivery_completed = AsyncMock(return_value=False)
    queue.publish_progress = AsyncMock(side_effect=lambda ev: published.append(ev))
    queue.release_user_slot = AsyncMock()

    job_repo = MagicMock()
    job_repo.purge_job_permanently = AsyncMock()
    delivery_router = MagicMock()
    delivery_router.try_deliver_cached = AsyncMock(return_value=None)

    with pytest.raises(asyncio.CancelledError):
        await process_media_task(
            task,
            job_repo=job_repo,
            queue=queue,
            registry=registry,
            processor=MagicMock(),
            delivery_router=delivery_router,
            temp_root=tmp_path,
            max_file_size_bytes=50_000_000,
        )

    assert any(
        getattr(ev, "stage", None) == "Cancelled" and getattr(ev, "completed", False) is True
        for ev in published
    )
    queue.release_user_slot.assert_awaited_once_with(user_id=55, job_id=jid)


@pytest.mark.asyncio
async def test_m4_direct_mode_jobs_visible_in_status_and_cancel_all() -> None:
    from bot.services.orchestrator import OrchestratorJobService

    jid = str(uuid4())
    job_repo = MagicMock()
    job_repo.list_active_user_jobs = AsyncMock(return_value=[])
    job_repo.get_owned_job = AsyncMock(return_value=None)
    job_repo.purge_job_permanently = AsyncMock()

    queue = MagicMock()
    queue.list_active_user_jobs = AsyncMock(return_value=[jid])
    queue.request_cancel = AsyncMock()
    queue.release_user_slot = AsyncMock()

    svc = OrchestratorJobService(
        job_repo=job_repo,
        queue=queue,
        registry=MagicMock(),
        user_repo=MagicMock(),
    )

    jobs = await svc.list_user_jobs(user_id=101)
    assert len(jobs) == 1
    assert jobs[0].job_id == jid
    assert jobs[0].stage == "Processing"

    cancelled = await svc.cancel_all_user_jobs(user_id=101)
    assert cancelled == 1
    queue.request_cancel.assert_awaited_once_with(jid)
    queue.release_user_slot.assert_awaited_once_with(user_id=101, job_id=jid)
