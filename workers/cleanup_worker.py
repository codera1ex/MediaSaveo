"""Scheduled orphan temp-directory reaper and 1-minute safety auto-delete worker."""

import asyncio
import contextlib
import shutil
import time
from pathlib import Path
from typing import Any, cast

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from redis.asyncio import Redis

from bot.services.bot_factory import build_bot_from_settings
from core.config import get_settings
from core.delivery.auto_delete import pop_due_autodeletes, schedule_message_autodelete
from core.logging import configure_logging, get_logger
from core.queue.job_queue import (
    PROCESSING_INFLIGHT_KEY,
    PROCESSING_LEASES_KEY,
    RedisJobQueue,
)
from core.queue.redis_client import close_redis_client, get_redis_client_from_settings
from core.runtime import install_shutdown_signals
from database.repositories.cache_repo import MediaCacheRepository
from database.repositories.job_repo import JobRepository
from database.session import create_session_factory, create_warm_engine_from_settings

logger = get_logger("workers.cleanup")


def _workspace_last_activity_ts(workspace_dir: Path) -> float:
    """Return newest mtime among workspace_dir and any nested active download files."""
    latest = workspace_dir.stat().st_mtime
    with contextlib.suppress(OSError):
        for entry in workspace_dir.rglob("*"):
            with contextlib.suppress(OSError):
                entry_mtime = entry.stat().st_mtime
                if entry_mtime > latest:
                    latest = entry_mtime
    return latest


async def get_active_leased_job_ids(redis_client: Redis | None) -> set[str]:
    """Return job IDs currently leased or in-flight in Redis so the reaper never deletes them."""
    active_ids: set[str] = set()
    if redis_client is None:
        return active_ids
    with contextlib.suppress(Exception):
        r_client = cast(Any, redis_client)
        if hasattr(redis_client, "hkeys"):
            inflight = await r_client.hkeys(PROCESSING_INFLIGHT_KEY)
            active_ids.update(str(jid) for jid in inflight)
        if hasattr(redis_client, "zrange"):
            leased = await r_client.zrange(PROCESSING_LEASES_KEY, 0, -1)
            active_ids.update(str(jid) for jid in leased)
    return active_ids


def reap_orphaned_workspaces(
    temp_root: Path,
    *,
    ttl_seconds: int = 3600,
    now_ts: float | None = None,
    active_job_ids: set[str] | None = None,
) -> int:
    """Delete job temp directories older than ttl_seconds and return count removed."""
    if not temp_root.exists() or not temp_root.is_dir():
        return 0

    current_ts = now_ts if now_ts is not None else time.time()
    protected = active_job_ids or set()
    removed = 0
    for child in temp_root.iterdir():
        if not child.is_dir():
            continue
        if child.name in protected:
            continue
        try:
            age = current_ts - _workspace_last_activity_ts(child)
            if age > ttl_seconds:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


async def process_due_autodeletes(bot: Bot, redis_client: Redis | None) -> int:
    """Delete any scheduled temporary safety messages whose 1-minute TTL expired."""
    due_entries = await pop_due_autodeletes(redis_client)
    deleted = 0
    for entry in due_entries:
        try:
            await bot.delete_message(chat_id=entry.chat_id, message_id=entry.message_id)
            deleted += 1
        except TelegramRetryAfter as exc:
            wait_s = min(float(exc.retry_after) + 0.5, 10.0)
            await asyncio.sleep(wait_s)
            try:
                await bot.delete_message(chat_id=entry.chat_id, message_id=entry.message_id)
                deleted += 1
            except (TelegramBadRequest, TelegramForbiddenError):
                continue
            except (TelegramNetworkError, TelegramRetryAfter, TimeoutError):
                with contextlib.suppress(Exception):
                    await schedule_message_autodelete(
                        redis_client,
                        chat_id=entry.chat_id,
                        message_id=entry.message_id,
                        delay_seconds=int(max(15.0, wait_s + 15.0)),
                    )
        except (TelegramNetworkError, TimeoutError):
            with contextlib.suppress(Exception):
                await schedule_message_autodelete(
                    redis_client,
                    chat_id=entry.chat_id,
                    message_id=entry.message_id,
                    delay_seconds=30,
                )
        except (TelegramBadRequest, TelegramForbiddenError):
            continue
    return deleted


async def purge_orphaned_db_records(
    *,
    job_repo: JobRepository,
    cache_repo: MediaCacheRepository,
    queue: RedisJobQueue,
    max_age_seconds: int = 1800,
) -> tuple[int, int, int]:
    """Hard-delete orphaned jobs/media items, cache rows, and stale Redis cache keys."""
    jobs_purged = await job_repo.purge_orphaned_jobs(max_age_seconds=max_age_seconds)
    cache_rows_purged = await cache_repo.purge_all()
    redis_keys_purged = await queue.purge_stale_cache_keys()
    return jobs_purged, cache_rows_purged, redis_keys_purged


async def run_cleanup_worker(interval_seconds: int = 900) -> None:
    """Periodically reap orphaned workspaces, stale DB/Redis metadata, and auto-deletes."""
    settings = get_settings()
    configure_logging(log_level=settings.log_level, log_format=settings.log_format)
    engine = await create_warm_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    job_repo = JobRepository(session_factory)
    cache_repo = MediaCacheRepository(session_factory)
    redis_client = get_redis_client_from_settings(settings)
    queue = RedisJobQueue(redis_client)
    bot = build_bot_from_settings(settings)

    stop_event = asyncio.Event()
    install_shutdown_signals(stop_event)

    logger.info("cleanup_worker_started", interval_seconds=interval_seconds)
    last_reap_at = 0.0
    try:
        while not stop_event.is_set():
            try:
                await process_due_autodeletes(bot, redis_client)
                now = time.monotonic()
                if (now - last_reap_at) >= interval_seconds:
                    active_job_ids = await get_active_leased_job_ids(redis_client)
                    removed = reap_orphaned_workspaces(
                        settings.job_temp_root,
                        ttl_seconds=settings.job_temp_ttl_seconds,
                        active_job_ids=active_job_ids,
                    )
                    shm_root = Path("/dev/shm/mediasaveo/jobs")
                    if shm_root.exists():
                        removed += reap_orphaned_workspaces(
                            shm_root,
                            ttl_seconds=settings.job_temp_ttl_seconds,
                            active_job_ids=active_job_ids,
                        )
                    if removed > 0:
                        logger.info("reaped_orphaned_workspaces", count=removed)

                    jobs_purged, cache_purged, redis_purged = await purge_orphaned_db_records(
                        job_repo=job_repo,
                        cache_repo=cache_repo,
                        queue=queue,
                        max_age_seconds=settings.job_temp_ttl_seconds,
                    )
                    if jobs_purged or cache_purged or redis_purged:
                        logger.info(
                            "purged_orphaned_metadata",
                            jobs=jobs_purged,
                            cache_rows=cache_purged,
                            redis_keys=redis_purged,
                        )
                    last_reap_at = now
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("cleanup_worker_loop_error")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=5.0)
    finally:
        await bot.session.close()
        await close_redis_client()
        await engine.dispose()
        logger.info("cleanup_worker_stopped")


if __name__ == "__main__":
    asyncio.run(run_cleanup_worker())
