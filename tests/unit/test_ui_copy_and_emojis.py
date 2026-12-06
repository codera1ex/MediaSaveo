"""Unit tests for crisp UI copy and inline keyboard button emojis."""

from unittest.mock import AsyncMock

import pytest

from bot.keyboards.common import (
    build_force_join_keyboard,
    build_help_keyboard,
    build_limits_keyboard,
    build_referral_keyboard,
    build_start_keyboard,
    build_status_keyboard,
)
from bot.keyboards.media import build_cancel_keyboard
from bot.services.callback_store import InMemoryCallbackStore
from bot.ui.messages import (
    build_channel_locked_card,
    build_help_message,
    build_limits_message,
    build_start_message,
    build_status_card,
)


def _button_texts(markup) -> list[str]:  # type: ignore[no-untyped-def]
    return [btn.text for row in markup.inline_keyboard for btn in row]


def test_start_and_subview_captions_are_concise_and_clean() -> None:
    start_msg = build_start_message("Alex")
    assert "<b>Media Saveo Bot</b>" in start_msg
    assert "/start" not in start_msg
    assert "/help" not in start_msg
    assert len(start_msg) < 280

    help_msg = build_help_message()
    assert "Help &amp; Usage" in help_msg
    assert len(help_msg) < 320

    limits_msg = build_limits_message()
    assert "Limits &amp; Rules" in limits_msg
    assert len(limits_msg) < 260

    locked_msg = build_channel_locked_card("https://t.me/example")
    assert "Channel Membership Required" in locked_msg

    status_msg = build_status_card([])
    assert "No active downloads." in status_msg


def test_common_inline_keyboards_have_clean_emojis() -> None:
    start_btns = _button_texts(build_start_keyboard("mediasaveobot"))
    assert start_btns == [
        "📖 Guide",
        "⚡ Limits",
        "📊 Status",
        "⭐ Invite & Earn",
        "👥 Add to Group",
    ]

    assert _button_texts(build_help_keyboard()) == ["⚡ Limits", "🏠 Home"]
    assert _button_texts(build_limits_keyboard()) == ["📖 Guide", "🏠 Home"]
    assert _button_texts(build_status_keyboard()) == ["🔄 Refresh", "🏠 Home"]

    ref_btns = _button_texts(build_referral_keyboard("https://t.me/bot?start=ref_1"))
    assert ref_btns == [
        "🔗 Share Invite Link",
        "💸 Withdraw (15+ ⭐)",
        "🔄 Refresh",
        "🏠 Home",
    ]

    fj_btns = _button_texts(build_force_join_keyboard("https://t.me/channel"))
    assert fj_btns == ["📢 Join Channel", "✅ I Joined — Verify"]


@pytest.mark.asyncio
async def test_media_cancel_keyboard_has_emoji() -> None:
    store = InMemoryCallbackStore()
    store.create_token = AsyncMock(return_value="tok123")  # type: ignore[method-assign]
    kb = await build_cancel_keyboard(store=store, user_id=1, job_id="job1")
    assert _button_texts(kb) == ["✖️ Cancel"]
