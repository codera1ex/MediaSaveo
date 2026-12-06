"""Structured, non-blocking Telegram log channel helpers for downloads, starts, and blocks."""

import contextlib
from html import escape

from aiogram import Bot

from bot.services.telegram_retry import send_with_flood_guard


def _format_user_identity(
    *,
    user_id: int,
    username: str | None = None,
    display_name: str | None = None,
) -> str:
    parts: list[str] = []
    if display_name:
        parts.append(escape(display_name))
    if username:
        parts.append(f"@{escape(username.lstrip('@'))}")
    label = " · ".join(parts) if parts else "User"
    return f"{label} (<code>{user_id}</code>)"


async def send_download_log(
    *,
    bot: Bot | None,
    channel_id: int | None,
    title: str | None,
    url: str,
    user_id: int,
    source_name: str,
    surface: str,
    username: str | None = None,
    display_name: str | None = None,
    chat_id: int | None = None,
    chat_title: str | None = None,
) -> bool:
    """Send a structured download log entry to DOWNLOAD_LOG_CHANNEL_ID without failing jobs."""
    if bot is None or not channel_id:
        return False

    safe_title = escape((title or "Media File")[:180])
    safe_source = escape(source_name or "Unknown")
    safe_url = escape(url[:500])
    user_line = _format_user_identity(
        user_id=user_id,
        username=username,
        display_name=display_name,
    )
    if surface == "Group" and chat_id is not None:
        surface_label = (
            f"Group: {escape(chat_title)} ({chat_id})" if chat_title else f"Group ({chat_id})"
        )
    else:
        surface_label = surface

    text = (
        "📥 <b>Download Completed</b>\n\n"
        "<blockquote>"
        f"• <b>Title:</b> {safe_title}\n"
        f"• <b>Source:</b> <code>{safe_source}</code>\n"
        f"• <b>Surface:</b> <code>{escape(surface_label)}</code>\n"
        f"• <b>User:</b> {user_line}\n"
        f"• <b>Link:</b> <code>{safe_url}</code>"
        "</blockquote>"
    )
    with contextlib.suppress(Exception):
        res = await send_with_flood_guard(
            lambda: bot.send_message(
                chat_id=channel_id,
                text=text,
                disable_web_page_preview=True,
            ),
            scope="download_log_channel",
            chat_id=channel_id,
            retry_once=False,
        )
        return res is not None
    return False


async def send_user_first_start_log(
    *,
    bot: Bot | None,
    channel_id: int | None,
    user_id: int,
    username: str | None = None,
    display_name: str | None = None,
    referrer_id: int | None = None,
    referrer_username: str | None = None,
    referrer_code: str | None = None,
) -> bool:
    """Log first-time user /start and referral attribution to USER_LOG_CHANNEL_ID."""
    if bot is None or not channel_id:
        return False

    user_line = _format_user_identity(
        user_id=user_id,
        username=username,
        display_name=display_name,
    )
    if referrer_id is not None:
        ref_parts: list[str] = []
        if referrer_username:
            ref_parts.append(f"@{escape(referrer_username.lstrip('@'))}")
        ref_parts.append(f"<code>{referrer_id}</code>")
        if referrer_code:
            ref_parts.append(f"(<code>{escape(referrer_code)}</code>)")
        ref_line = " ".join(ref_parts)
    else:
        ref_line = "None / Direct"

    text = (
        "🆕 <b>New User Started Bot</b>\n\n"
        "<blockquote>"
        f"• <b>User:</b> {user_line}\n"
        f"• <b>Referred By:</b> {ref_line}"
        "</blockquote>"
    )
    with contextlib.suppress(Exception):
        res = await send_with_flood_guard(
            lambda: bot.send_message(chat_id=channel_id, text=text),
            scope="user_log_channel",
            chat_id=channel_id,
            retry_once=False,
        )
        return res is not None
    return False


async def send_user_blocked_log(
    *,
    bot: Bot | None,
    channel_id: int | None,
    user_id: int,
    username: str | None = None,
    display_name: str | None = None,
) -> bool:
    """Log when a user blocks/stops the bot in private chat to USER_LOG_CHANNEL_ID."""
    if bot is None or not channel_id:
        return False

    user_line = _format_user_identity(
        user_id=user_id,
        username=username,
        display_name=display_name,
    )
    text = (
        "🚫 <b>User Blocked Bot</b>\n\n"
        "<blockquote>"
        f"• <b>User:</b> {user_line}"
        "</blockquote>"
    )
    with contextlib.suppress(Exception):
        res = await send_with_flood_guard(
            lambda: bot.send_message(chat_id=channel_id, text=text),
            scope="user_log_channel",
            chat_id=channel_id,
            retry_once=False,
        )
        return res is not None
    return False
