"""Unit tests for download/user log channels and owner+private-DM /admin lock."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.enums import ChatMemberStatus
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message

from bot.handlers.start_help import handle_start, handle_user_blocked_bot
from bot.middlewares.auth_admin import AdminOnlyFilter
from bot.services.channel_logs import (
    send_download_log,
    send_user_blocked_log,
    send_user_first_start_log,
)
from core.config import Settings


@pytest.mark.asyncio
async def test_download_log_channel_formats_dm_group_and_inline_and_noops_when_unset() -> None:
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=1))

    # No-op when channel_id is None
    assert (
        await send_download_log(
            bot=bot,
            channel_id=None,
            title="Test",
            url="https://example.com/v",
            user_id=1,
            source_name="YouTube",
            surface="Bot DM",
        )
        is False
    )
    bot.send_message.assert_not_awaited()

    # DM log
    assert (
        await send_download_log(
            bot=bot,
            channel_id=-100111,
            title="Clip <1>",
            url="https://youtube.com/watch?v=1",
            user_id=42,
            username="alice",
            source_name="YouTube",
            surface="Bot DM",
        )
        is True
    )
    dm_text = bot.send_message.call_args.kwargs["text"]
    assert "Bot DM" in dm_text
    assert "Clip &lt;1&gt;" in dm_text
    assert "@alice" in dm_text

    # Group log
    await send_download_log(
        bot=bot,
        channel_id=-100111,
        title="Group Clip",
        url="https://terabox.com/s/1",
        user_id=43,
        source_name="TeraBox",
        surface="Group",
        chat_id=-100999,
        chat_title="Media Group",
    )
    grp_text = bot.send_message.call_args.kwargs["text"]
    assert "Group: Media Group (-100999)" in grp_text
    assert "TeraBox" in grp_text

    # Inline Chat log
    await send_download_log(
        bot=bot,
        channel_id=-100111,
        title="Inline Clip",
        url="https://instagram.com/reel/1",
        user_id=44,
        source_name="Instagram",
        surface="Inline Chat",
    )
    assert "Inline Chat" in bot.send_message.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_first_start_and_user_block_log_channels() -> None:
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=1))
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="mediasaveo_test_bot"))

    # Direct helper tests
    await send_user_first_start_log(
        bot=bot,
        channel_id=-100222,
        user_id=501,
        username="bob",
        display_name="Bob",
        referrer_id=None,
    )
    assert "None / Direct" in bot.send_message.call_args.kwargs["text"]

    await send_user_blocked_log(
        bot=bot,
        channel_id=-100222,
        user_id=501,
        username="bob",
        display_name="Bob",
    )
    assert "User Blocked Bot" in bot.send_message.call_args.kwargs["text"]

    # End-to-end handle_start logs first-time start with referral attribution
    bot.send_message.reset_mock()
    user_repo = MagicMock()
    user_repo.upsert_user_track_new = AsyncMock(return_value=(SimpleNamespace(), True))
    user_repo.attribute_referral = AsyncMock(return_value=(True, "attributed"))
    user_repo.get_referral_stats = AsyncMock(
        return_value={"referred_by_user_id": 777, "referral_count": 0}
    )
    user_repo.get_user = AsyncMock(return_value=SimpleNamespace(username="inviter_u"))

    settings = Settings(
        bot_token="123456:TESTTOKEN",
        user_log_channel_id=-100222,
        admin_user_ids=[999],
    )
    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=502, first_name="Newbie", username="newbie")
    msg.chat = SimpleNamespace(id=502, type="private")
    msg.text = "/start ref_777"
    msg.bot = bot
    msg.answer_photo = AsyncMock()
    msg.answer = AsyncMock()

    await handle_start(msg, user_repo=user_repo, settings=settings)
    sent_texts = [c.kwargs["text"] for c in bot.send_message.call_args_list]
    assert any("New User Started Bot" in t and "@inviter_u" in t for t in sent_texts)

    # End-to-end handle_user_blocked_bot logs block in private chat
    bot.send_message.reset_mock()
    event = MagicMock(spec=ChatMemberUpdated)
    event.chat = SimpleNamespace(id=502, type="private")
    event.new_chat_member = SimpleNamespace(status=ChatMemberStatus.KICKED)
    event.from_user = SimpleNamespace(id=502, first_name="Newbie", username="newbie")
    event.bot = bot

    await handle_user_blocked_bot(event, settings=settings)
    assert "User Blocked Bot" in bot.send_message.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_admin_filter_requires_owner_and_private_dm() -> None:
    flt = AdminOnlyFilter()

    # Owner in private DM -> allowed
    owner_dm = MagicMock(spec=Message)
    owner_dm.from_user = SimpleNamespace(id=111)
    owner_dm.chat = SimpleNamespace(id=111, type="private")
    assert await flt(owner_dm, admin_user_ids=[111]) is True

    # Owner in group / supergroup -> rejected!
    owner_group = MagicMock(spec=Message)
    owner_group.from_user = SimpleNamespace(id=111)
    owner_group.chat = SimpleNamespace(id=-100555, type="supergroup")
    assert await flt(owner_group, admin_user_ids=[111]) is False

    # Owner callback in group -> rejected!
    owner_cb_group = MagicMock(spec=CallbackQuery)
    owner_cb_group.from_user = SimpleNamespace(id=111)
    owner_cb_group.message = owner_group
    assert await flt(owner_cb_group, admin_user_ids=[111]) is False

    # Non-owner in private DM -> rejected!
    non_owner_dm = MagicMock(spec=Message)
    non_owner_dm.from_user = SimpleNamespace(id=222)
    non_owner_dm.chat = SimpleNamespace(id=222, type="private")
    assert await flt(non_owner_dm, admin_user_ids=[111]) is False
