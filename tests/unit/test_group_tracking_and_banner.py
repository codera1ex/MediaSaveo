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


@pytest.mark.asyncio
async def test_dm_re_start_deletes_previous_bot_start_message() -> None:
    from bot.handlers.start_help import _LAST_START_MSG_IDS, handle_start

    clear_visual_caches()
    _LAST_START_MSG_IDS.clear()

    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="mediasaveo_test_bot"))
    bot.delete_message = AsyncMock()

    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=707, first_name="Ari", username="ari")
    msg.chat = SimpleNamespace(id=707, type="private")
    msg.text = "/start"
    msg.bot = bot
    msg.answer_photo = AsyncMock(
        side_effect=[
            SimpleNamespace(message_id=1001),
            SimpleNamespace(message_id=1002),
        ]
    )
    msg.answer = AsyncMock()

    # First /start sends message 1001, nothing to delete yet
    await handle_start(msg, user_repo=None)
    bot.delete_message.assert_not_awaited()
    assert _LAST_START_MSG_IDS[707] == 1001

    # Second /start deletes message 1001 and records 1002
    await handle_start(msg, user_repo=None)
    bot.delete_message.assert_awaited_once_with(chat_id=707, message_id=1001)
    assert _LAST_START_MSG_IDS[707] == 1002


@pytest.mark.asyncio
async def test_admin_broadcast_to_users_and_added_groups() -> None:
    from aiogram.exceptions import TelegramForbiddenError

    from bot.handlers.admin import handle_admin_broadcast

    user_repo = MagicMock()
    user_repo.count_users = AsyncMock(return_value=2)
    user_repo.list_active_group_ids = AsyncMock(return_value=[-100111, -100222])
    user_repo.list_broadcast_user_ids = AsyncMock(return_value=[11, 22])

    admin_repo = MagicMock()
    admin_repo.record_audit_log = AsyncMock()

    admin_msg = MagicMock(spec=Message)
    admin_msg.from_user = SimpleNamespace(id=999)
    admin_msg.chat = SimpleNamespace(id=999, type="private")
    admin_msg.text = "/broadcast Maintenance complete!"
    admin_msg.answer = AsyncMock()

    await handle_admin_broadcast(admin_msg, user_repo=user_repo, redis_client=None)
    markup = admin_msg.answer.call_args.kwargs["reply_markup"]
    all_cb_data = [
        btn.callback_data for row in markup.inline_keyboard for btn in row if btn.callback_data
    ]
    both_cb = next(c for c in all_cb_data if c.startswith("adm:bc_all:"))
    assert any(c.startswith("adm:bc_groups:") for c in all_cb_data)
    assert any(c.startswith("adm:bc_ok:") for c in all_cb_data)

    bot = MagicMock()
    bot.send_message = AsyncMock(
        side_effect=[
            None,
            TelegramForbiddenError(method=MagicMock(), message="Forbidden"),
            None,
            None,
        ]
    )
    cb = MagicMock(spec=CallbackQuery)
    cb.from_user = SimpleNamespace(id=999)
    cb.bot = bot
    cb.message = MagicMock(spec=Message)
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()
    cb.data = both_cb

    await handle_admin_callback(cb, admin_repo=admin_repo, user_repo=user_repo, redis_client=None)
    assert bot.send_message.await_count == 4
    final_text = cb.message.edit_text.call_args.args[0]
    assert "Total: <b>4</b>" in final_text
    assert "Sent: <b>3</b>" in final_text
    assert "Blocked/Skipped: <b>1</b>" in final_text


@pytest.mark.asyncio
async def test_admin_repo_list_group_chats_triggers_backfill() -> None:
    from database.repositories.admin_repo import AdminRepository

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(all=lambda: [(-100777, 5)]),  # backfill_groups_from_jobs
            SimpleNamespace(
                scalars=lambda: SimpleNamespace(
                    all=lambda: [
                        SimpleNamespace(
                            chat_id=-100777,
                            title=None,
                            is_active=True,
                            total_downloads=5,
                            today_downloads=0,
                        )
                    ]
                )
            ),
        ]
    )
    mock_session.add = MagicMock()
    mock_session.commit = AsyncMock()

    class _Ctx:
        async def __aenter__(self):
            return mock_session

        async def __aexit__(self, *args: object):
            return None

    repo = AdminRepository(lambda: _Ctx())  # type: ignore[arg-type]
    groups = await repo.list_group_chats(limit=10)
    assert len(groups) == 1
    assert groups[0].chat_id == -100777
    assert groups[0].total_downloads == 5
    mock_session.add.assert_called_once()
