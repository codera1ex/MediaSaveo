"""Unit tests for visual file_id caching, hot-path speedups, and referral system."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, FSInputFile, Message

from bot.handlers.admin import handle_admin_callback, handle_admin_referrals
from bot.handlers.start_help import (
    handle_force_join_verify,
    handle_group_mention,
    handle_menu_callback,
    handle_referral,
    handle_start,
    handle_withdraw,
)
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
            "star_balance": 6,
            "referred_by_user_id": None,
            "pending_withdrawals": 0,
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
        verify_now=True,
    )
    caption = msg.answer_photo.call_args.kwargs["caption"]
    assert "Referral verified" in caption

    # /referral command renders personal link & count
    await handle_referral(msg, user_repo=user_repo)
    ref_text = msg.answer.call_args.kwargs["text"]
    assert "https://t.me/mediasaveo_test_bot?start=ref_a1b2c3d4" in ref_text
    assert "Friends Invited: <b>3</b>" in ref_text
    assert "6 ⭐" in ref_text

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
    assert "Verified Referrals: <b>12</b>" in admin_msg.answer.call_args.args[0]
    assert "top_ref" in admin_msg.answer.call_args.args[0]

    cb = MagicMock(spec=CallbackQuery)
    cb.from_user = SimpleNamespace(id=111)
    cb.message = admin_msg
    cb.answer = AsyncMock()
    cb.data = "adm:referrals"
    await handle_admin_callback(cb, admin_repo=admin_repo, user_repo=user_repo)
    assert "Referral Overview" in admin_msg.edit_text.call_args.args[0]


@pytest.mark.asyncio
async def test_group_mention_activates_welcome_banner() -> None:
    clear_visual_caches()
    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="mediasaveo_test_bot"))

    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=10, first_name="Sam")
    msg.chat = SimpleNamespace(id=-100123, type="supergroup")
    msg.text = "Hey @mediasaveo_test_bot help!"
    msg.caption = None
    msg.bot = bot
    msg.answer_photo = AsyncMock()
    msg.answer = AsyncMock()

    await handle_group_mention(msg)
    msg.answer_photo.assert_awaited_once()
    assert "Media Saveo Bot" in msg.answer_photo.call_args.kwargs["caption"]

    # Unrelated group message does not trigger a response
    msg.answer_photo.reset_mock()
    msg.text = "just chatting here"
    await handle_group_mention(msg)
    msg.answer_photo.assert_not_awaited()


@pytest.mark.asyncio
async def test_referral_force_join_pending_until_verify_then_dual_confirmation() -> None:
    clear_visual_caches()
    fj = MagicMock()
    fj.is_enabled = True
    fj.invalidate = AsyncMock()
    fj.check_membership = AsyncMock(return_value=False)

    user_repo = MagicMock()
    user_repo.upsert_user = AsyncMock()
    user_repo.attribute_referral = AsyncMock(return_value=(True, "pending"))
    user_repo.complete_pending_referral = AsyncMock(return_value=(True, 1001, 2))

    bot = MagicMock()
    bot.send_message = AsyncMock()

    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=2002, first_name="Zoe", username="zoe")
    msg.chat = SimpleNamespace(id=2002, type="private")
    msg.text = "/start ref_1001"
    msg.bot = bot
    msg.answer_photo = AsyncMock()
    msg.answer = AsyncMock()

    await handle_start(msg, user_repo=user_repo, force_join_service=fj)
    user_repo.attribute_referral.assert_awaited_once_with(
        referred_user_id=2002,
        referral_code="ref_1001",
        verify_now=False,
    )
    assert "join our channel" in msg.answer_photo.call_args.kwargs["caption"].lower()
    bot.send_message.assert_not_awaited()

    # Now user joins channel and taps Verify -> dual confirmation!
    fj.check_membership = AsyncMock(return_value=True)
    cb_msg = MagicMock(spec=Message)
    cb_msg.edit_text = AsyncMock()
    cb = MagicMock(spec=CallbackQuery)
    cb.from_user = SimpleNamespace(id=2002, first_name="Zoe")
    cb.bot = bot
    cb.message = cb_msg
    cb.answer = AsyncMock()

    await handle_force_join_verify(cb, force_join_service=fj, user_repo=user_repo)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.call_args.kwargs["chat_id"] == 1001
    assert "+2 ⭐" in bot.send_message.call_args.kwargs["text"]
    assert "+2 ⭐" in cb_msg.edit_text.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_star_withdrawal_and_admin_approval() -> None:
    user_repo = MagicMock()
    user_repo.create_star_withdrawal = AsyncMock(
        return_value=(True, "Withdrawal request #5 for 15 stars submitted.", None)
    )
    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=3003)
    msg.text = "/withdraw 15"
    msg.answer = AsyncMock()

    await handle_withdraw(msg, user_repo=user_repo)
    assert "15 stars submitted" in msg.answer.call_args.args[0]

    # Admin approves withdrawal #5
    wd = SimpleNamespace(id=5, user_id=3003, amount_stars=15, status="approved")
    admin_repo = MagicMock()
    admin_repo.resolve_star_withdrawal = AsyncMock(return_value=(True, wd))
    admin_repo.record_audit_log = AsyncMock()
    admin_repo.list_star_withdrawals = AsyncMock(return_value=[])

    bot = MagicMock()
    bot.send_message = AsyncMock()
    admin_msg = MagicMock(spec=Message)
    admin_msg.edit_text = AsyncMock()

    cb = MagicMock(spec=CallbackQuery)
    cb.from_user = SimpleNamespace(id=111)
    cb.bot = bot
    cb.message = admin_msg
    cb.answer = AsyncMock()
    cb.data = "adm:wd_approve:5"

    await handle_admin_callback(cb, admin_repo=admin_repo)
    admin_repo.resolve_star_withdrawal.assert_awaited_once_with(
        withdrawal_id=5,
        approve=True,
        admin_user_id=111,
    )
    bot.send_message.assert_awaited_once()
    assert "Approved" in bot.send_message.call_args.kwargs["text"]


def test_alembic_single_head_includes_referral_migration() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config("alembic.ini")
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert heads == ["20261206_0003"]


def test_error_card_includes_halocaine_and_start_keyboard_has_add_to_group() -> None:
    from bot.keyboards.common import build_start_keyboard
    from bot.ui.messages import build_error_card

    err = build_error_card("Video unavailable")
    assert "@halocaine" in err
    assert "Video unavailable" in err

    kb = build_start_keyboard("mediasaveo_test_bot")
    urls = [btn.url for row in kb.inline_keyboard for btn in row if btn.url]
    assert "https://t.me/mediasaveo_test_bot?startgroup=true" in urls


@pytest.mark.asyncio
async def test_inline_query_deep_link_consumed_by_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bot.handlers.inline import handle_inline_query

    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="mediasaveo_test_bot"))

    iq = MagicMock()
    iq.query = "https://example.com/clip.mp4"
    iq.bot = bot
    iq.answer = AsyncMock()

    await handle_inline_query(iq, media_cache=None, compat_registry=None)
    results = iq.answer.call_args.kwargs["results"]
    deep_link = results[0].reply_markup.inline_keyboard[0][0].url
    assert deep_link is not None
    assert "?start=dl_" in deep_link
    token_payload = deep_link.split("?start=", 1)[1]

    captured: list[str] = []

    async def _fake_intake(message: Message, **kwargs: object) -> None:
        _ = message
        captured.append(str(kwargs.get("raw_text")))

    monkeypatch.setattr("bot.handlers.start_help._process_url_intake", _fake_intake)

    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=919, first_name="Eve", username="eve")
    msg.chat = SimpleNamespace(id=919, type="private")
    msg.text = f"/start {token_payload}"
    msg.bot = bot

    await handle_start(msg, user_repo=None)
    assert captured == ["https://example.com/clip.mp4"]


@pytest.mark.asyncio
async def test_force_join_middleware_records_pending_referral_before_locking() -> None:
    from bot.middlewares.force_join import ForceJoinMiddleware
    from bot.services.force_join import ForceJoinService

    fj = ForceJoinService(channel_id="-100777", channel_url="https://t.me/testch")
    mw = ForceJoinMiddleware()
    handler = AsyncMock()

    bot = MagicMock()
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="left"))

    user_repo = MagicMock()
    user_repo.upsert_user = AsyncMock()
    user_repo.attribute_referral = AsyncMock(return_value=(True, "pending"))

    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=505, first_name="Kai", username="kai")
    msg.chat = SimpleNamespace(id=505, type="private")
    msg.text = "/start ref_999"
    msg.answer = AsyncMock()

    res = await mw(
        handler,
        msg,
        {
            "force_join_service": fj,
            "bot": bot,
            "admin_user_ids": [],
            "user_repo": user_repo,
        },
    )
    assert res is None
    handler.assert_not_awaited()
    user_repo.attribute_referral.assert_awaited_once_with(
        referred_user_id=505,
        referral_code="ref_999",
        verify_now=False,
    )
    assert "Channel Membership Required" in msg.answer.call_args.args[0]
