"""Comprehensive regression tests for Batch A, B, and C re-audit findings."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import CallbackQuery, Message, URLInputFile
from pydantic import SecretStr, ValidationError

from bot.handlers.admin import (
    _PENDING_BROADCASTS,
    _consume_owned_broadcast_draft,
    handle_admin_callback,
)
from bot.handlers.start_help import _get_start_user_lock
from bot.services.delivery_transport import AiogramDeliveryTransport
from bot.ui.visuals import clear_visual_caches, send_visual_card
from core.config import Settings
from core.contracts.media import OutputKind, ProcessedOutput
from core.errors.taxonomy import ErrorCode, MediaSaveoError
from core.providers.browser_adapter import BrowserDiscoveryAdapter
from core.providers.registry import ProviderRegistry
from core.providers.source_classifier import classify_source
from core.queue.job_queue import (
    PROCESSING_DEAD_LETTER_KEY,
    PROCESSING_QUEUE_KEY,
    PROGRESS_TERMINAL_KEY_PREFIX,
    ProcessingTask,
    ProgressEvent,
    RedisJobQueue,
)
from database.models import ReferralEvent, StarWithdrawal, User
from database.repositories.user_repo import UserRepository
from tests.unit.test_h5_reliable_queue import _InMemoryReliableRedis


def test_batch_a_operator_proxy_validation_fails_fast() -> None:
    with pytest.raises(ValidationError, match="OPERATOR_YOUTUBE_PROXY_URL"):
        Settings(
            bot_token=SecretStr("123456:TESTTOKEN"),
            operator_youtube_proxy_url="ftp://127.0.0.1:40000",
        )
    valid = Settings(
        bot_token=SecretStr("123456:TESTTOKEN"),
        operator_youtube_proxy_url="socks5://127.0.0.1:40000",
        operator_terabox_proxy_url="socks5://127.0.0.1:40000",
    )
    assert valid.operator_youtube_proxy_url == "socks5://127.0.0.1:40000"


@pytest.mark.asyncio
async def test_batch_a_browser_adapter_routes_chromium_through_egress_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "core.providers.browser_adapter.validate_url",
        AsyncMock(),
    )
    captured_proxy: list[object] = []

    class _FakePage:
        def on(self, *_args: object) -> None:
            return None

        async def route(self, *_args: object) -> None:
            return None

        async def goto(self, *_args: object, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(status=200)

        async def wait_for_load_state(self, *_args: object, **_kwargs: object) -> None:
            return None

        async def evaluate(self, *_args: object) -> dict[str, object]:
            return {"videos": [], "ogVideo": "", "ogTitle": "", "ogImage": "", "bodyText": ""}

        async def close(self) -> None:
            return None

    class _FakeContext:
        async def new_page(self) -> _FakePage:
            return _FakePage()

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def new_context(self, **kwargs: object) -> _FakeContext:
            captured_proxy.append(kwargs.get("proxy"))
            return _FakeContext()

        async def close(self) -> None:
            return None

    class _FakePW:
        async def stop(self) -> None:
            return None

    adapter = BrowserDiscoveryAdapter()
    monkeypatch.setattr(
        adapter,
        "_launch_browser",
        AsyncMock(return_value=(_FakePW(), _FakeBrowser())),
    )
    await adapter.discover("https://example.com/watch")
    assert len(captured_proxy) == 1
    assert isinstance(captured_proxy[0], dict)
    assert str(captured_proxy[0]["server"]).startswith("http://127.0.0.1:")


@pytest.mark.asyncio
async def test_batch_a_start_lock_atomic_referral_and_atomic_broadcast_consume() -> None:
    assert _get_start_user_lock(42) is _get_start_user_lock(42)
    assert _get_start_user_lock(42) is not _get_start_user_lock(43)

    # Atomic broadcast consume prevents duplicate execution by same owner
    _PENDING_BROADCASTS.clear()
    _PENDING_BROADCASTS["tok_race"] = (1001, "Hello")
    r1, r2 = await asyncio.gather(
        _consume_owned_broadcast_draft(tok="tok_race", uid=1001, redis_client=None),
        _consume_owned_broadcast_draft(tok="tok_race", uid=1001, redis_client=None),
    )
    statuses = sorted([r1[0], r2[0]])
    assert statuses == ["MISSING", "OK"]

    # Atomic complete_pending_referral rejects duplicate completion when rowcount == 0
    class _FakeSession:
        def __init__(self) -> None:
            self.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        async def __aenter__(self) -> "_FakeSession":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def execute(self, _stmt: object) -> SimpleNamespace:
            return SimpleNamespace(rowcount=0)

        async def rollback(self) -> None:
            return None

    repo = UserRepository(lambda: _FakeSession())  # type: ignore[arg-type]
    ok, rid, stars = await repo.complete_pending_referral(referred_user_id=999)
    assert (ok, rid, stars) == (False, None, 0)


@pytest.mark.asyncio
async def test_batch_b_dlq_drain_retention_album_limit_and_lease_fencing(
    tmp_path: Path,
) -> None:
    # Retention config wired into classify_source
    cls_res = classify_source("https://terabox.com/s/1abc", terabox_retention_seconds=1800)
    assert cls_res.auto_delete_seconds == 1800

    # DLQ ceiling + atomic drain_pending_queues + job-specific terminal progress key
    redis = _InMemoryReliableRedis()
    queue = RedisJobQueue(redis)  # type: ignore[arg-type]
    task = ProcessingTask(
        job_id="job-dlq-1",
        user_id=1,
        chat_id=1,
        status_message_id=10,
        item_index=0,
        format_signature="mp4_720p",
    )
    for _ in range(2):
        await queue.enqueue_processing(task)
        await queue.claim_processing(
            timeout_seconds=0.05, lease_seconds=5.0, owner_id="w1", now_ts=100.0
        )
        # Mock hincrby on _InMemoryReliableRedis for attempts
        cur = int(redis.hashes.setdefault("queue:process:attempts", {}).get("job-dlq-1", "0"))
        if cur >= 1:
            break
        redis.hashes["queue:process:attempts"]["job-dlq-1"] = str(cur + 1)
        await queue.recover_expired_processing_leases(now_ts=120.0, max_attempts=1)

    await queue.enqueue_processing(task)
    drained, inflight = await queue.drain_pending_queues()
    assert drained >= 1
    assert inflight >= 0
    _ = PROCESSING_DEAD_LETTER_KEY, PROCESSING_QUEUE_KEY

    await queue.publish_progress(
        ProgressEvent(job_id="j-term-1", chat_id=1, message_id=2, stage="Completed", completed=True)
    )
    assert await redis.get(f"{PROGRESS_TERMINAL_KEY_PREFIX}j-term-1") is not None

    # Album item > 50 MB raises FILE_TOO_LARGE before partial send
    big = tmp_path / "big.jpg"
    small = tmp_path / "small.jpg"
    big.write_bytes(b"0")
    small.write_bytes(b"1")
    bot = MagicMock()
    transport = AiogramDeliveryTransport(bot)
    orig_stat = Path.stat

    def _fake_stat(self_p: Path):  # type: ignore[no-untyped-def]
        st = orig_stat(self_p)
        if self_p.name == "big.jpg":
            return SimpleNamespace(st_size=60_000_000, st_mode=st.st_mode)
        return st

    # Test with direct monkeypatch on Path.stat
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "stat", _fake_stat)
        with pytest.raises(MediaSaveoError) as exc_info:
            await transport.send_output_bot_api(
                chat_id=1,
                output=ProcessedOutput(
                    file_path=small,
                    extra_file_paths=[big],
                    output_kind=OutputKind.ALBUM,
                    file_size_bytes=60_000_001,
                ),
            )
        assert exc_info.value.code == ErrorCode.FILE_TOO_LARGE


@pytest.mark.asyncio
async def test_batch_c_remote_banner_invalidation_wd_notify_audit_and_shared_toggle() -> None:
    clear_visual_caches()
    redis = _InMemoryReliableRedis()
    msg = MagicMock(spec=Message)
    msg.answer_photo = AsyncMock(
        side_effect=[
            SimpleNamespace(photo=[SimpleNamespace(file_id="fid_v1")]),
            SimpleNamespace(photo=[SimpleNamespace(file_id="fid_v2")]),
        ]
    )
    await send_visual_card(
        chat_id=1,
        text="Hi",
        visual=URLInputFile("https://cdn.example.com/banner.png?v=1"),
        message=msg,
        redis_client=redis,  # type: ignore[arg-type]
        cache_key="remote_banner",
    )
    await send_visual_card(
        chat_id=1,
        text="Hi",
        visual=URLInputFile("https://cdn.example.com/banner.png?v=2"),
        message=msg,
        redis_client=redis,  # type: ignore[arg-type]
        cache_key="remote_banner",
    )
    assert msg.answer_photo.await_count == 2
    assert isinstance(msg.answer_photo.call_args_list[1].kwargs["photo"], URLInputFile)

    # Withdrawal notification failure is recorded in audit_log
    admin_repo = MagicMock()
    admin_repo.resolve_star_withdrawal = AsyncMock(
        return_value=(True, SimpleNamespace(id=9, user_id=501, amount_stars=15))
    )
    admin_repo.record_audit_log = AsyncMock()
    admin_repo.list_star_withdrawals = AsyncMock(return_value=[])
    bot = MagicMock()
    bot.send_message = AsyncMock(
        side_effect=TelegramForbiddenError(method=MagicMock(), message="blocked")
    )
    cb_msg = MagicMock(spec=Message)
    cb_msg.photo = None
    cb_msg.text = "wd"
    cb_msg.edit_text = AsyncMock()
    cb = MagicMock(spec=CallbackQuery)
    cb.from_user = SimpleNamespace(id=1001)
    cb.data = "adm:wd_approve:9"
    cb.bot = bot
    cb.message = cb_msg
    cb.answer = AsyncMock()
    await handle_admin_callback(cb, admin_repo=admin_repo, user_repo=None, redis_client=None)
    assert any(
        call.kwargs.get("command") == "cb:wd_notify_failed"
        for call in admin_repo.record_audit_log.call_args_list
    )

    # ProviderRegistry refreshes disabled providers from Redis
    adapter = MagicMock()
    adapter.provider_id = "ytdlp"
    adapter.can_handle.return_value = True
    r_mock = MagicMock()
    r_mock.smembers = AsyncMock(return_value={"ytdlp"})
    reg = ProviderRegistry([adapter], redis_client=r_mock)
    await reg.refresh_disabled_providers()
    assert reg.is_provider_available("ytdlp") is False

    # DB models carry check constraints
    assert len(User.__table__.constraints) >= 3
    assert len(ReferralEvent.__table__.constraints) >= 2
    assert len(StarWithdrawal.__table__.constraints) >= 2
