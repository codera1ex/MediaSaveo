"""Unit tests for welcome_banner.png resolution, group tracking, and admin failure panels."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.enums import ChatMemberStatus
from aiogram.types import CallbackQuery, ChatMemberUpdated, FSInputFile, Message

from bot.handlers.admin import (
    handle_admin_callback,
    handle_admin_failures,
    handle_admin_groups,
)
from bot.handlers.start_help import (
    get_welcome_banner_path,
    handle_bot_added_to_group,
    handle_user_blocked_bot,
)
from bot.ui.visuals import clear_visual_caches, resolve_welcome_banner


def test_welcome_banner_png_exists_and_resolves_by_default() -> None:
    clear_visual_caches()
    banner_path = get_welcome_banner_path()
    assert banner_path.name == "welcome_banner.png"
    assert banner_path.is_file()

    resolved = resolve_welcome_banner(None)
    assert isinstance(resolved, FSInputFile)
    assert resolved.path == banner_path


@pytest.mark.asyncio
async def test_group_join_and_remove_my_chat_member_tracks_group_state() -> None:
    clear_visual_caches()
    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="mediasaveo_test_bot"))
    bot.send_photo = AsyncMock()
    bot.send_message = AsyncMock()

    user_repo = MagicMock()
    user_repo.upsert_group_chat = AsyncMock()
    user_repo.mark_group_inactive = AsyncMock(return_value=True)

    # Bot added to supergroup -> upsert_group_chat(is_active=True) + welcome_banner.png
    add_event = MagicMock(spec=ChatMemberUpdated)
    add_event.chat = SimpleNamespace(id=-100888, type="supergroup", title="Video Lounge")
    add_event.bot = bot

    await handle_bot_added_to_group(add_event, user_repo=user_repo)
    user_repo.upsert_group_chat.assert_awaited_once_with(
        chat_id=-100888,
        title="Video Lounge",
        chat_type="supergroup",
        is_active=True,
    )
    bot.send_photo.assert_awaited_once()
    assert isinstance(bot.send_photo.call_args.kwargs["photo"], FSInputFile)
    assert bot.send_photo.call_args.kwargs["photo"].path.name == "welcome_banner.png"

    # Bot kicked/left from supergroup -> mark_group_inactive
    rem_event = MagicMock(spec=ChatMemberUpdated)
    rem_event.chat = SimpleNamespace(id=-100888, type="supergroup", title="Video Lounge")
    rem_event.new_chat_member = SimpleNamespace(status=ChatMemberStatus.KICKED)
    rem_event.bot = bot

    await handle_user_blocked_bot(rem_event, user_repo=user_repo)
    user_repo.mark_group_inactive.assert_awaited_once_with(chat_id=-100888)


@pytest.mark.asyncio
async def test_admin_groups_and_failures_panels_render_real_records() -> None:
    admin_repo = MagicMock()
    admin_repo.list_group_chats = AsyncMock(
        return_value=[
            SimpleNamespace(
                chat_id=-100444,
                title="Creators Hub",
                is_active=True,
                total_downloads=18,
                today_downloads=4,
            )
        ]
    )
    admin_repo.list_recent_errors = AsyncMock(
        return_value=[
            SimpleNamespace(
                error_code="ACCESS_RESTRICTED",
                provider_id="terabox",
                user_id=909,
                error_message="Private share link requires password",
            )
        ]
    )

    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=111)
    msg.answer = AsyncMock()
    msg.edit_text = AsyncMock()

    await handle_admin_groups(msg, admin_repo=admin_repo)
    grp_text = msg.answer.call_args.args[0]
    assert "Creators Hub" in grp_text
    assert "-100444" in grp_text
    assert "<b>18</b> dl (today: <b>4</b>)" in grp_text

    await handle_admin_failures(msg, admin_repo=admin_repo)
    fail_text = msg.answer.call_args.args[0]
    assert "ACCESS_RESTRICTED" in fail_text
    assert "terabox" in fail_text
    assert "Private share link requires password" in fail_text

    # Callback routing for adm:groups and adm:failures
    cb = MagicMock(spec=CallbackQuery)
    cb.from_user = SimpleNamespace(id=111)
    cb.message = msg
    cb.answer = AsyncMock()

    cb.data = "adm:groups"
    await handle_admin_callback(cb, admin_repo=admin_repo)
    assert "Creators Hub" in msg.edit_text.call_args.args[0]

    cb.data = "adm:failures"
    await handle_admin_callback(cb, admin_repo=admin_repo)
    assert "ACCESS_RESTRICTED" in msg.edit_text.call_args.args[0]
