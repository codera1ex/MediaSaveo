"""Unit tests for premium UI visuals, calm Please wait state, and expanded admin controls."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery, FSInputFile, Message, URLInputFile

from bot.handlers.admin import (
    handle_admin_ban_toggle,
    handle_admin_callback,
    handle_admin_set_limit,
    handle_admin_system,
    handle_admin_user_lookup,
)
from bot.handlers.callbacks import handle_media_callback
from bot.handlers.start_help import handle_force_join_verify, handle_menu_callback
from bot.handlers.urls import handle_url_message
from bot.middlewares.auth_admin import AdminOnlyFilter
from bot.services.callback_store import CallbackPayload, InMemoryCallbackStore, make_callback_data
from bot.ui.progress import PLEASE_WAIT_TEXT
from bot.ui.visuals import (
    resolve_bot_dp,
    resolve_menu_banner,
    resolve_visual_asset,
    resolve_welcome_banner,
    safe_edit_message,
)
from core.config import Settings
from core.contracts.media import (
    DiscoveryCountKind,
    DiscoveryResult,
    MediaFormat,
    MediaItem,
    OutputKind,
)
from core.providers.compatibility_registry import CompatibilityRegistry
from core.queue.circuit_breaker import ProviderCircuitBreaker


class _FakeRedisAdmin:
    def __init__(self) -> None:
        self.store: dict[str, str] = {
            "bot:paused": "1",
            "disc:abc": "cached",
            "fj:member:-100:55": "1",
            "cb:tok1": "payload",
            "rl:user:42": "5",
        }

    async def ping(self) -> bool:
        return True

    async def llen(self, _key: str) -> int:
        return 2

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        _ = ex
        self.store[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if self.store.pop(key, None) is not None:
                removed += 1
        return removed

    async def scan_iter(self, match: str | None = None, count: int = 100):
        _ = count
        prefix = (match or "").rstrip("*")
        for key in list(self.store.keys()):
            if not prefix or key.startswith(prefix):
                yield key


def test_visual_asset_resolution_and_missing_fallback(tmp_path: Path) -> None:
    missing_file = tmp_path / "does_not_exist.jpg"
    existing_file = tmp_path / "custom_banner.jpg"
    existing_file.write_bytes(b"jpg")

    assert resolve_visual_asset(missing_file, None) is None
    assert isinstance(resolve_visual_asset(existing_file, None), FSInputFile)
    assert isinstance(
        resolve_visual_asset(missing_file, "https://example.com/banner.jpg"),
        URLInputFile,
    )

    settings = Settings(
        bot_token="123456:TESTTOKEN",
        welcome_banner_path=existing_file,
        menu_banner_url="https://example.com/menu.png",
        bot_dp_path=missing_file,
    )
    assert isinstance(resolve_welcome_banner(settings), FSInputFile)
    assert isinstance(resolve_menu_banner(settings), URLInputFile)
    assert resolve_bot_dp(settings) is None


@pytest.mark.asyncio
async def test_safe_edit_message_and_menu_fj_callbacks_handle_photo_and_text() -> None:
    photo_msg = MagicMock(spec=Message)
    photo_msg.photo = [SimpleNamespace(file_id="p1")]
    photo_msg.edit_caption = AsyncMock()
    photo_msg.edit_text = AsyncMock()

    assert await safe_edit_message(photo_msg, "Updated caption") is True
    photo_msg.edit_caption.assert_awaited_once()
    photo_msg.edit_text.assert_not_awaited()

    # fj:verify on a photo message edits caption rather than text
    svc = MagicMock()
    svc.is_enabled = True
    svc.invalidate = AsyncMock()
    svc.check_membership = AsyncMock(return_value=True)

    cb = MagicMock(spec=CallbackQuery)
    cb.from_user = SimpleNamespace(id=10, first_name="Mia")
    cb.bot = MagicMock()
    cb.message = photo_msg
    cb.answer = AsyncMock()

    await handle_force_join_verify(cb, force_join_service=svc)
    assert photo_msg.edit_caption.await_count == 2

    # menu:status and unknown menu:* callback
    job_svc = MagicMock()
    job_svc.list_user_jobs = AsyncMock(return_value=[])
    cb.data = "menu:status"
    await handle_menu_callback(cb, job_service=job_svc)
    assert "Active Jobs" in photo_msg.edit_caption.call_args.kwargs["caption"]

    cb.data = "menu:unknown"
    await handle_menu_callback(cb, job_service=job_svc)
    assert "Unknown menu action" in cb.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_please_wait_state_has_no_inline_buttons_during_active_processing() -> None:
    store = InMemoryCallbackStore()
    fmt = MediaFormat(
        format_id="22",
        format_signature="mp4_720p",
        label="720p MP4",
        ext="mp4",
        output_kind=OutputKind.VIDEO_MP4,
    )
    item = MediaItem(
        item_index=0,
        title="Clip",
        source_url="https://example.com/v",
        duration_seconds=15,
        formats=[fmt],
    )
    discovery = DiscoveryResult(
        provider_id="ytdlp",
        normalized_url="https://example.com/v",
        url_hash="b" * 64,
        count_kind=DiscoveryCountKind.SINGLE,
        items=[item],
        total_available_count=1,
    )

    svc = MagicMock()
    svc.supports_direct_download = True
    svc.enqueue_direct_download = AsyncMock(return_value="job-direct-1")
    svc.get_discovery = AsyncMock(return_value=discovery)
    svc.enqueue_processing = AsyncMock()

    status_msg = MagicMock(spec=Message)
    status_msg.message_id = 77
    status_msg.chat = SimpleNamespace(id=50)
    status_msg.edit_text = AsyncMock()

    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=50)
    msg.chat = SimpleNamespace(id=50, type="private")
    msg.text = "https://example.com/v"
    msg.caption = None
    msg.bot = None
    msg.answer = AsyncMock(return_value=status_msg)

    await handle_url_message(msg, job_service=svc, callback_store=store)
    assert msg.answer.call_args.args[0] == PLEASE_WAIT_TEXT
    assert msg.answer.call_args.kwargs.get("reply_markup") is None

    # Format selection callback switches to calm Please wait... with no inline buttons
    tok = await store.create_token(
        CallbackPayload(
            user_id=50,
            job_id="job-1",
            action="fmt",
            item_index=0,
            format_signature="mp4_720p",
        )
    )
    cb = MagicMock(spec=CallbackQuery)
    cb.data = make_callback_data(tok)
    cb.from_user = SimpleNamespace(id=50)
    cb.message = status_msg
    cb.answer = AsyncMock()

    await handle_media_callback(cb, callback_store=store, job_service=svc)
    assert status_msg.edit_text.call_args.args[0] == PLEASE_WAIT_TEXT
    assert status_msg.edit_text.call_args.kwargs["reply_markup"] is None


@pytest.mark.asyncio
async def test_expanded_admin_panels_user_controls_and_safe_cache_purge() -> None:
    flt = AdminOnlyFilter()
    non_admin = MagicMock(spec=Message)
    non_admin.from_user = SimpleNamespace(id=999)
    assert await flt(non_admin, admin_user_ids=[111]) is False

    redis = _FakeRedisAdmin()
    registry = CompatibilityRegistry.load_from_manifests()
    breaker = ProviderCircuitBreaker()
    breaker.record_failure("terabox")

    admin_repo = MagicMock()
    admin_repo.get_queue_summary = AsyncMock(
        return_value={"PENDING": 1, "DISCOVERING": 0, "PROCESSING": 2, "FAILED": 3, "COMPLETED": 9}
    )
    admin_repo.list_active_jobs = AsyncMock(return_value=[])
    admin_repo.list_failed_jobs = AsyncMock(return_value=[])
    admin_repo.clear_failed_jobs = AsyncMock(return_value=3)
    admin_repo.clear_stuck_jobs = AsyncMock(return_value=1)
    admin_repo.set_provider_status = AsyncMock()
    admin_repo.record_audit_log = AsyncMock()
    admin_repo.count_user_active_jobs = AsyncMock(return_value=1)

    target_user = SimpleNamespace(
        telegram_user_id=42,
        username="demo_user",
        is_banned=False,
        max_concurrent_jobs=2,
    )
    user_repo = MagicMock()
    user_repo.count_users = AsyncMock(return_value=10)
    user_repo.list_recent_users = AsyncMock(return_value=[target_user])
    user_repo.get_user = AsyncMock(return_value=target_user)
    user_repo.get_user_by_username = AsyncMock(return_value=target_user)
    user_repo.set_user_banned = AsyncMock(return_value=target_user)
    user_repo.set_user_max_concurrent_jobs = AsyncMock(return_value=target_user)

    admin_msg = MagicMock(spec=Message)
    admin_msg.from_user = SimpleNamespace(id=111)
    admin_msg.answer = AsyncMock()
    admin_msg.edit_text = AsyncMock()

    await handle_admin_system(
        admin_msg,
        admin_repo=admin_repo,
        redis_client=redis,  # type: ignore[arg-type]
        compat_registry=registry,
        circuit_breaker=breaker,
    )
    assert "System &amp; Health Overview" in admin_msg.answer.call_args.args[0]

    # Toggle provider via callback and reset breaker
    cb = MagicMock(spec=CallbackQuery)
    cb.from_user = SimpleNamespace(id=111)
    cb.message = admin_msg
    cb.answer = AsyncMock()
    cb.data = "adm:prov_toggle:terabox"
    await handle_admin_callback(
        cb,
        admin_repo=admin_repo,
        user_repo=user_repo,
        redis_client=redis,  # type: ignore[arg-type]
        compat_registry=registry,
        circuit_breaker=breaker,
    )
    assert registry.entries["terabox"].status == "disabled"

    cb.data = "adm:prov_reset:terabox"
    await handle_admin_callback(
        cb,
        admin_repo=admin_repo,
        user_repo=user_repo,
        redis_client=redis,  # type: ignore[arg-type]
        compat_registry=registry,
        circuit_breaker=breaker,
    )
    assert breaker.snapshot()["terabox"]["failures"] == 0

    # Clear failed jobs and purge safe cache (bot:paused must survive!)
    cb.data = "adm:clear_failed"
    await handle_admin_callback(
        cb,
        admin_repo=admin_repo,
        user_repo=user_repo,
        redis_client=redis,  # type: ignore[arg-type]
    )
    admin_repo.clear_failed_jobs.assert_awaited_once()

    cb.data = "adm:purge_cache"
    await handle_admin_callback(
        cb,
        admin_repo=admin_repo,
        user_repo=user_repo,
        redis_client=redis,  # type: ignore[arg-type]
    )
    assert "bot:paused" in redis.store
    assert "disc:abc" not in redis.store

    # User lookup, ban, and set_limit commands
    admin_msg.text = "/user @demo_user"
    await handle_admin_user_lookup(
        admin_msg,
        user_repo=user_repo,
        admin_repo=admin_repo,
        redis_client=redis,  # type: ignore[arg-type]
    )
    assert "demo_user" in admin_msg.answer.call_args.args[0]

    admin_msg.text = "/ban 42"
    await handle_admin_ban_toggle(admin_msg, user_repo=user_repo, admin_repo=admin_repo)
    user_repo.set_user_banned.assert_awaited_with(42, True)

    admin_msg.text = "/set_limit 42 5"
    await handle_admin_set_limit(admin_msg, user_repo=user_repo, admin_repo=admin_repo)
    user_repo.set_user_max_concurrent_jobs.assert_awaited_with(42, 5)
