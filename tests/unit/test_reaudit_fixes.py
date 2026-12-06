"""Regression tests for re-audit findings on feat/premium-ui-admin."""

import asyncio
from types import SimpleNamespace

import pytest
import yt_dlp  # type: ignore[import-untyped]
from pydantic import SecretStr

from core.config import Settings
from core.delivery.mtproto_client import BotTokenMTProtoUploader
from core.providers.ytdlp_adapter import _SSRFGuardedYoutubeDL
from core.queue.job_queue import (
    BROWSER_DISCOVERY_QUEUE_KEY,
    DISCOVERY_QUEUE_KEY,
    DiscoveryTask,
    RedisJobQueue,
)
from database.models import StarWithdrawal, User
from database.repositories.admin_repo import AdminRepository
from database.repositories.user_repo import UserRepository
from tests.unit.test_h5_reliable_queue import _InMemoryReliableRedis


@pytest.mark.asyncio
async def test_discovery_and_browser_queues_support_lease_claim_recovery_and_ack() -> None:
    redis = _InMemoryReliableRedis()
    queue = RedisJobQueue(redis)  # type: ignore[arg-type]

    d_task = DiscoveryTask(
        job_id="disc-1", user_id=1, chat_id=1, status_message_id=10, url="https://example.com/a"
    )
    b_task = DiscoveryTask(
        job_id="brow-1", user_id=2, chat_id=2, status_message_id=20, url="https://example.com/b"
    )
    await queue.enqueue_discovery(d_task)
    await queue.enqueue_browser_discovery(b_task)

    c_disc = await queue.claim_discovery(
        timeout_seconds=0.05, lease_seconds=10.0, owner_id="dw1", now_ts=100.0
    )
    c_brow = await queue.claim_browser_discovery(
        timeout_seconds=0.05, lease_seconds=10.0, owner_id="bw1", now_ts=100.0
    )
    assert c_disc is not None and c_disc.task.job_id == "disc-1"
    assert c_brow is not None and c_brow.task.job_id == "brow-1"

    # Expired leases recover both tasks back to their queues
    assert await queue.recover_expired_discovery_leases(now_ts=115.0) == ["disc-1"]
    assert await queue.recover_expired_browser_discovery_leases(now_ts=115.0) == ["brow-1"]
    assert await redis.llen(DISCOVERY_QUEUE_KEY) == 1
    assert await redis.llen(BROWSER_DISCOVERY_QUEUE_KEY) == 1

    # Re-claim and ack
    c_disc2 = await queue.claim_discovery(timeout_seconds=0.05, owner_id="dw2")
    c_brow2 = await queue.claim_browser_discovery(timeout_seconds=0.05, owner_id="bw2")
    assert c_disc2 is not None and await queue.ack_discovery("disc-1", owner_id="dw2") is True
    assert (
        c_brow2 is not None and await queue.ack_browser_discovery("brow-1", owner_id="bw2") is True
    )


@pytest.mark.asyncio
async def test_atomic_withdrawal_and_reject_refund_prevent_double_spend_or_double_refund() -> None:
    user_obj = User(telegram_user_id=501, username="bob", star_balance=20)
    wd_obj = StarWithdrawal(id=7, user_id=501, amount_stars=20, status="rejected")
    executed: list[str] = []

    class _FakeSession:
        def __init__(self, *, allow_update: bool) -> None:
            self._allow_update = allow_update
            self.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
            self.added: list[object] = []

        async def __aenter__(self) -> "_FakeSession":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def execute(self, stmt: object) -> SimpleNamespace:
            sql_text = str(stmt)
            executed.append(sql_text)
            if "SELECT" in sql_text.upper():
                return SimpleNamespace(scalar_one_or_none=lambda: user_obj)
            return SimpleNamespace(rowcount=1 if self._allow_update else 0)

        def add(self, obj: object) -> None:
            self.added.append(obj)

        async def commit(self) -> None:
            return None

        async def rollback(self) -> None:
            return None

        async def refresh(self, _obj: object) -> None:
            return None

        async def get(self, model: object, _pk: int) -> object:
            if model is User:
                return user_obj
            return wd_obj

    # Concurrent withdrawal when conditional UPDATE affects 0 rows -> rejected cleanly
    user_repo_race = UserRepository(lambda: _FakeSession(allow_update=False))  # type: ignore[arg-type]
    ok_wd, msg_wd, created_wd = await user_repo_race.create_star_withdrawal(
        user_id=501, amount_stars=20
    )
    assert ok_wd is False
    assert created_wd is None
    assert "Insufficient" in msg_wd

    # Duplicate reject when conditional UPDATE affects 0 rows -> no double refund
    executed.clear()
    admin_repo_race = AdminRepository(lambda: _FakeSession(allow_update=False))  # type: ignore[arg-type]
    ok_rej, _ = await admin_repo_race.resolve_star_withdrawal(
        withdrawal_id=7, approve=False, admin_user_id=1
    )
    assert ok_rej is False
    assert not any("UPDATE users" in s for s in executed)


def test_ytdlp_validate_extracted_urls_blocks_private_manifest_and_config_retention() -> None:
    with (
        _SSRFGuardedYoutubeDL({"quiet": True}, allow_non_standard_ports=True) as ydl,
        pytest.raises(yt_dlp.utils.DownloadError, match="SSRF blocked"),
    ):
        ydl.validate_extracted_urls({"manifest_url": "http://127.0.0.1:8080/live.m3u8"})

    settings = Settings(bot_token=SecretStr("123456:TESTTOKEN"))
    assert settings.terabox_retention_seconds == 3600


@pytest.mark.asyncio
async def test_mtproto_uploader_isolates_message_ids_per_task() -> None:
    uploader = BotTokenMTProtoUploader(api_id=123, api_hash="hash", bot_token="123:tok")

    async def _worker(mid: int, delay: float) -> tuple[int, ...]:
        uploader._reset_message_ids()
        await asyncio.sleep(delay)
        uploader._record_message_id(mid)
        return uploader.pop_last_message_ids()

    r1, r2 = await asyncio.gather(_worker(111, 0.02), _worker(222, 0.01))
    assert r1 == (111,)
    assert r2 == (222,)
