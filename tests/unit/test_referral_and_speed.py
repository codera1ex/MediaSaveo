"""Unit tests for visual file_id caching, hot-path speedups, and referral system."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, FSInputFile, Message

from bot.handlers.admin import handle_admin_callback, handle_admin_referrals
from bot.handlers.start_help import handle_menu_callback, handle_referral, handle_start
from bot.services.orchestrator import OrchestratorJobService
from bot.ui.visuals import clear_visual_caches, send_visual_card


class _FakeRedisCache:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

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


@pytest.mark.asyncio
async def test_visual_card_caches_telegram_file_id_and_evicts_on_bad_request(
    tmp_path: Path,
) -> None:
    clear_visual_caches()
    banner = tmp_path / "banner.jpg"
    banner.write_bytes(b"img-bytes")
    visual = FSInputFile(banner)
    redis = _FakeRedisCache()

    msg = MagicMock(spec=Message)
    msg.answer_photo = AsyncMock(
        return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="AgACAg_cached_fid")])
    )
    msg.answer = AsyncMock()

    # 1st call uploads FSInputFile and caches file_id
    await send_visual_card(
        chat_id=10,
        text="Hello",
        visual=visual,
        message=msg,
        redis_client=redis,  # type: ignore[arg-type]
        cache_key="test_banner",
    )
    assert isinstance(msg.answer_photo.call_args.kwargs["photo"], FSInputFile)
    assert redis.store["visual:file_id:test_banner"] == "AgACAg_cached_fid"

    # 2nd call reuses cached string file_id (no disk upload)
    await send_visual_card(
        chat_id=10,
        text="Hello again",
        visual=visual,
        message=msg,
        redis_client=redis,  # type: ignore[arg-type]
        cache_key="test_banner",
    )
    assert msg.answer_photo.call_args.kwargs["photo"] == "AgACAg_cached_fid"

    # If cached file_id fails with BadRequest, it evicts and retries with FSInputFile
    msg.answer_photo.side_effect = [
        TelegramBadRequest(method=MagicMock(), message="Bad Request: wrong file identifier"),
        SimpleNamespace(photo=[SimpleNamespace(file_id="AgACAg_refreshed")]),
    ]
    await send_visual_card(
        chat_id=10,
        text="Retry",
        visual=visual,
        message=msg,
        redis_client=redis,  # type: ignore[arg-type]
        cache_key="test_banner",
    )
    assert redis.store["visual:file_id:test_banner"] == "AgACAg_refreshed"


@pytest.mark.asyncio
async def test_start_referral_attribution_and_referral_views() -> None:
    clear_visual_caches()
    user_repo = MagicMock()
    user_repo.upsert_user = AsyncMock()
    user_repo.attribute_referral = AsyncMock(return_value=(True, "attributed"))
    user_repo.get_referral_stats = AsyncMock(
        return_value={
            "referral_code": "ref_a1b2c3d4",
            "referral_count": 3,
            "referral_bonus_quota": 3,
            "referred_by_user_id": None,
        }
    )

    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="mediasaveo_test_bot"))

    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=202, first_name="Leo", username="leo")
    msg.chat = SimpleNamespace(id=202, type="private")
    msg.text = "/start ref_referrer1"
    msg.bot = bot
    msg.answer = AsyncMock()
    msg.answer_photo = AsyncMock()

    await handle_start(msg, user_repo=user_repo)
    user_repo.attribute_referral.assert_awaited_once_with(
        referred_user_id=202,
        referral_code="ref_referrer1",
    )
    caption = msg.answer_photo.call_args.kwargs["caption"]
    assert "Referral invite applied" in caption

    # /referral command renders personal link & count
    await handle_referral(msg, user_repo=user_repo)
    ref_text = msg.answer.call_args.kwargs["text"]
    assert "https://t.me/mediasaveo_test_bot?start=ref_a1b2c3d4" in ref_text
    assert "Friends Invited: <b>3</b>" in ref_text
    assert "+6" in ref_text

    # menu:referral callback edits cleanly
    cb_msg = MagicMock(spec=Message)
    cb_msg.photo = [SimpleNamespace(file_id="p1")]
    cb_msg.edit_caption = AsyncMock()
    cb = MagicMock(spec=CallbackQuery)
    cb.data = "menu:referral"
    cb.from_user = SimpleNamespace(id=202, first_name="Leo")
    cb.bot = bot
    cb.message = cb_msg
    cb.answer = AsyncMock()

    await handle_menu_callback(cb, user_repo=user_repo)
    assert "Invite &amp; Earn" in cb_msg.edit_caption.call_args.kwargs["caption"]


@pytest.mark.asyncio
async def test_orchestrator_applies_referral_bonus_to_rate_limit() -> None:
    user_repo = MagicMock()
    user_repo.get_referral_bonus = AsyncMock(return_value=3)
    queue = MagicMock()
    queue.check_user_rate_limit = AsyncMock(return_value=True)
    queue.is_queue_overloaded = AsyncMock(return_value=False)

    orch = OrchestratorJobService(
        user_repo=user_repo,
        job_repo=MagicMock(),
        queue=queue,
        registry=MagicMock(),
        rate_limit_requests=10,
        referral_bonus_requests_per_ref=2,
        referral_max_bonus_requests=20,
    )
    await orch._check_rate_limit_and_backpressure(555)
    assert queue.check_user_rate_limit.call_args.kwargs["max_requests"] == 16

    # Cached in memory on subsequent call (no extra DB hit)
    await orch._check_rate_limit_and_backpressure(555)
    assert user_repo.get_referral_bonus.await_count == 1


@pytest.mark.asyncio
async def test_admin_referral_overview_command_and_callback() -> None:
    admin_repo = MagicMock()
    admin_repo.get_referral_summary = AsyncMock(
        return_value={"total_referrals": 12, "active_referrers": 4}
    )
    user_repo = MagicMock()
    user_repo.get_top_referrers = AsyncMock(
        return_value=[SimpleNamespace(telegram_user_id=77, username="top_ref", referral_count=7)]
    )

    admin_msg = MagicMock(spec=Message)
    admin_msg.from_user = SimpleNamespace(id=111)
    admin_msg.answer = AsyncMock()
    admin_msg.edit_text = AsyncMock()

    await handle_admin_referrals(admin_msg, admin_repo=admin_repo, user_repo=user_repo)
    assert "Total Referrals: <b>12</b>" in admin_msg.answer.call_args.args[0]
    assert "top_ref" in admin_msg.answer.call_args.args[0]

    cb = MagicMock(spec=CallbackQuery)
    cb.from_user = SimpleNamespace(id=111)
    cb.message = admin_msg
    cb.answer = AsyncMock()
    cb.data = "adm:referrals"
    await handle_admin_callback(cb, admin_repo=admin_repo, user_repo=user_repo)
    assert "Referral Overview" in admin_msg.edit_text.call_args.args[0]


def test_alembic_single_head_includes_referral_migration() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config("alembic.ini")
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert heads == ["20261206_0002"]
