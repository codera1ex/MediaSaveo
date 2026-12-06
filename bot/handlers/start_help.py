"""/start, /help, /referral, group welcome banner, Force-Join verify, and menu callbacks."""

import asyncio
import contextlib
import inspect
from html import escape
from pathlib import Path
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import IS_MEMBER, IS_NOT_MEMBER, ChatMemberUpdatedFilter, Command, CommandStart
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineKeyboardMarkup, Message
from redis.asyncio import Redis

from bot.keyboards.common import (
    build_help_keyboard,
    build_limits_keyboard,
    build_referral_keyboard,
    build_start_keyboard,
    build_status_keyboard,
)
from bot.middlewares.auth_admin import is_admin_user
from bot.services.force_join import ForceJoinService
from bot.services.job_facade import BotJobService
from bot.services.telegram_retry import send_with_flood_guard
from bot.ui.messages import (
    build_help_message,
    build_limits_message,
    build_referral_card,
    build_start_message,
    build_status_card,
)
from bot.ui.stickers import send_optional_sticker
from bot.ui.visuals import (
    DEFAULT_WELCOME_BANNER_PATH,
    resolve_menu_banner,
    resolve_welcome_banner,
    safe_edit_message,
    send_visual_card,
)
from core.config import Settings
from database.repositories.user_repo import UserRepository

router = Router(name="start_help")

_WELCOME_BANNER_PATH = DEFAULT_WELCOME_BANNER_PATH
_GROUP_CHAT_TYPES = frozenset({"group", "supergroup"})
_CACHED_BOT_USERNAME: str | None = None


def get_welcome_banner_path(settings: Settings | None = None) -> Path:
    """Return the configured welcome banner path if present, else the bundled default asset."""
    configured = getattr(settings, "welcome_banner_path", None) if settings is not None else None
    if configured is not None:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return candidate
    return _WELCOME_BANNER_PATH


def _extract_start_payload(text: str | None) -> str | None:
    if not text:
        return None
    parts = text.strip().split(maxsplit=1)
    if len(parts) < 2:
        return None
    payload = parts[1].strip()
    return payload if payload else None


async def _resolve_bot_username(bot: Bot | None) -> str | None:
    global _CACHED_BOT_USERNAME
    if _CACHED_BOT_USERNAME:
        return _CACHED_BOT_USERNAME
    if bot is None:
        return None
    get_me = getattr(bot, "get_me", None)
    if not callable(get_me):
        return None
    with contextlib.suppress(Exception):
        me_res = get_me()
        me = await me_res if inspect.isawaitable(me_res) else me_res
        uname = getattr(me, "username", None)
        if isinstance(uname, str) and uname.strip():
            _CACHED_BOT_USERNAME = uname.strip().lstrip("@")
            return _CACHED_BOT_USERNAME
    return None


async def _send_welcome_card(
    *,
    chat_id: int,
    caption: str,
    reply_markup: InlineKeyboardMarkup,
    message: Message | None = None,
    bot: Bot | None = None,
    settings: Settings | None = None,
    redis_client: Redis | None = None,
) -> None:
    """Send the welcome banner image with HTML caption, falling back to text if needed."""
    visual = resolve_welcome_banner(settings)
    await send_visual_card(
        chat_id=chat_id,
        text=caption,
        reply_markup=reply_markup,
        visual=visual,
        message=message,
        bot=bot,
        redis_client=redis_client,
        cache_key="welcome_banner",
    )


async def _maybe_send_admin_start_alert(
    *,
    bot: Bot | None,
    settings: Settings | None,
    user_id: int,
    first_name: str | None,
    username: str | None,
) -> None:
    """Notify admin_alert_chat_id when a non-admin user starts the bot."""
    if bot is None or settings is None:
        return
    alert_chat_id = getattr(settings, "admin_alert_chat_id", None)
    if not alert_chat_id:
        return
    admin_ids = getattr(settings, "admin_user_ids", None) or []
    if is_admin_user(user_id, admin_ids):
        return

    display_name = escape(first_name or "User")
    handle = f"@{escape(username)}" if username else "no username"
    alert_text = (
        f"🆕 <b>New Bot Start</b>\n"
        f"👤 {display_name} ({handle}) · <code>{user_id}</code>"
    )
    await send_with_flood_guard(
        lambda: bot.send_message(chat_id=alert_chat_id, text=alert_text),
        scope="admin_alert",
        chat_id=alert_chat_id,
        retry_once=False,
    )


@router.message(CommandStart())
async def handle_start(
    message: Message,
    user_repo: UserRepository | None = None,
    settings: Settings | None = None,
    redis_client: Redis | None = None,
) -> None:
    """Greet user, register/update profile, attribute referral deep links, and send banner."""
    first_name: str | None = None
    is_group = str(getattr(message.chat, "type", "")).lower() in _GROUP_CHAT_TYPES
    bot = getattr(message, "bot", None)
    attributed = False

    if message.from_user is not None:
        first_name = message.from_user.first_name
        if user_repo is not None:
            await user_repo.upsert_user(
                message.from_user.id,
                username=message.from_user.username,
            )
            ref_code = _extract_start_payload(getattr(message, "text", None))
            if ref_code and not is_group:
                attr_fn = getattr(user_repo, "attribute_referral", None)
                if callable(attr_fn):
                    with contextlib.suppress(Exception):
                        res = attr_fn(
                            referred_user_id=message.from_user.id,
                            referral_code=ref_code,
                        )
                        outcome = await res if inspect.isawaitable(res) else res
                        if isinstance(outcome, tuple) and len(outcome) == 2 and outcome[0] is True:
                            attributed = True

    if not is_group:
        welcome_sticker = getattr(settings, "sticker_welcome_id", None) if settings else None
        await send_optional_sticker(bot, chat_id=message.chat.id, sticker_id=welcome_sticker)

    caption = build_start_message(first_name)
    if attributed and len(caption) + 60 <= 1024:
        caption = f"{caption}\n\n🎁 <i>Referral invite applied — welcome!</i>"

    if message.from_user is not None and not is_group:
        await asyncio.gather(
            _maybe_send_admin_start_alert(
                bot=bot,
                settings=settings,
                user_id=message.from_user.id,
                first_name=first_name,
                username=message.from_user.username,
            ),
            _send_welcome_card(
                chat_id=message.chat.id,
                caption=caption,
                reply_markup=build_start_keyboard(),
                message=message,
                bot=bot,
                settings=settings,
                redis_client=redis_client,
            ),
        )
    else:
        await _send_welcome_card(
            chat_id=message.chat.id,
            caption=caption,
            reply_markup=build_start_keyboard(),
            message=message,
            bot=bot,
            settings=settings,
            redis_client=redis_client,
        )


@router.my_chat_member(ChatMemberUpdatedFilter(IS_NOT_MEMBER >> IS_MEMBER))
async def handle_bot_added_to_group(
    event: ChatMemberUpdated,
    settings: Settings | None = None,
    redis_client: Redis | None = None,
) -> None:
    """Send welcome banner card when the bot is newly added to a group/supergroup."""
    chat_type = str(getattr(event.chat, "type", "")).lower()
    if chat_type not in _GROUP_CHAT_TYPES:
        return

    group_title = getattr(event.chat, "title", None)
    caption = build_start_message()
    if group_title:
        caption = f"🏠 <b>{escape(group_title)}</b>\n\n{caption}"
        if len(caption) > 1024:
            caption = caption[:1021] + "..."

    await _send_welcome_card(
        chat_id=event.chat.id,
        caption=caption,
        reply_markup=build_start_keyboard(),
        bot=getattr(event, "bot", None),
        settings=settings,
        redis_client=redis_client,
    )


@router.message(Command("help"))
async def handle_help(
    message: Message,
    settings: Settings | None = None,
    redis_client: Redis | None = None,
) -> None:
    """Display command guide card."""
    visual = resolve_menu_banner(settings)
    await send_visual_card(
        chat_id=message.chat.id,
        text=build_help_message(),
        reply_markup=build_help_keyboard(),
        visual=visual,
        message=message,
        bot=getattr(message, "bot", None),
        redis_client=redis_client,
        cache_key="menu_banner",
    )


async def _build_referral_view(
    *,
    user_id: int | None,
    bot: Bot | None,
    user_repo: UserRepository | None,
    settings: Settings | None,
) -> tuple[str, InlineKeyboardMarkup]:
    stats: dict[str, Any] = (
        await user_repo.get_referral_stats(user_id)
        if user_repo is not None and user_id is not None
        else {
            "referral_code": f"ref_{user_id or 0}",
            "referral_count": 0,
            "referral_bonus_quota": 0,
        }
    )
    code = str(stats.get("referral_code") or f"ref_{user_id or 0}")
    bot_username = await _resolve_bot_username(bot)
    invite_link = f"https://t.me/{bot_username}?start={code}" if bot_username else None
    per_ref = getattr(settings, "referral_bonus_requests_per_ref", 2) if settings else 2
    text = build_referral_card(
        referral_code=code,
        referral_count=int(stats.get("referral_count", 0)),
        referral_bonus_quota=int(stats.get("referral_bonus_quota", 0)),
        invite_link=invite_link,
        per_ref_bonus=per_ref,
    )
    return text, build_referral_keyboard(invite_link)


@router.message(Command("referral", "refer"))
async def handle_referral(
    message: Message,
    user_repo: UserRepository | None = None,
    settings: Settings | None = None,
) -> None:
    """Display personal referral link, count, and bonus quota."""
    uid = message.from_user.id if message.from_user else None
    text, markup = await _build_referral_view(
        user_id=uid,
        bot=getattr(message, "bot", None),
        user_repo=user_repo,
        settings=settings,
    )
    await message.answer(text=text, reply_markup=markup)


@router.callback_query(F.data == "fj:verify")
async def handle_force_join_verify(
    callback: CallbackQuery,
    force_join_service: ForceJoinService | None = None,
) -> None:
    """Re-verify channel membership on 'I Joined' button click."""
    if callback.from_user is None or callback.bot is None:
        with contextlib.suppress(TelegramBadRequest, TelegramRetryAfter):
            await callback.answer("Verification unavailable.", show_alert=True)
        return

    if force_join_service is None or not force_join_service.is_enabled:
        with contextlib.suppress(TelegramBadRequest, TelegramRetryAfter):
            await callback.answer("Access unlocked!")
        return

    await force_join_service.invalidate(callback.from_user.id)
    is_member = await force_join_service.check_membership(
        callback.bot,
        callback.from_user.id,
    )
    if not is_member:
        with contextlib.suppress(TelegramBadRequest, TelegramRetryAfter):
            await callback.answer(
                "Still not subscribed. Please join the channel first, then tap Verify.",
                show_alert=True,
            )
        return

    if isinstance(callback.message, Message):
        first_name = callback.from_user.first_name
        await safe_edit_message(
            callback.message,
            build_start_message(first_name),
            reply_markup=build_start_keyboard(),
            as_kwarg=True,
        )
    with contextlib.suppress(TelegramBadRequest, TelegramRetryAfter):
        await callback.answer("Verified! Welcome.")


@router.callback_query(F.data.startswith("menu:"))
async def handle_menu_callback(
    callback: CallbackQuery,
    job_service: BotJobService | None = None,
    user_repo: UserRepository | None = None,
    settings: Settings | None = None,
) -> None:
    """Handle symmetrical navigation callbacks between start, help, limits, status, referral."""
    if not isinstance(callback.message, Message):
        with contextlib.suppress(TelegramBadRequest, TelegramRetryAfter):
            await callback.answer("Menu is no longer available.", show_alert=False)
        return

    action = callback.data or "menu:start"
    if action == "menu:help":
        text = build_help_message()
        markup = build_help_keyboard()
    elif action == "menu:limits":
        text = build_limits_message()
        markup = build_limits_keyboard()
    elif action == "menu:status":
        jobs = (
            await job_service.list_user_jobs(user_id=callback.from_user.id)
            if job_service is not None and callback.from_user is not None
            else []
        )
        text = build_status_card(jobs)
        markup = build_status_keyboard()
    elif action == "menu:referral":
        uid = callback.from_user.id if callback.from_user else None
        text, markup = await _build_referral_view(
            user_id=uid,
            bot=callback.bot,
            user_repo=user_repo,
            settings=settings,
        )
    elif action == "menu:start":
        first_name = callback.from_user.first_name if callback.from_user else None
        text = build_start_message(first_name)
        markup = build_start_keyboard()
    else:
        with contextlib.suppress(TelegramBadRequest, TelegramRetryAfter):
            await callback.answer("Unknown menu action.", show_alert=False)
        return

    await safe_edit_message(callback.message, text, reply_markup=markup)
    with contextlib.suppress(TelegramBadRequest, TelegramRetryAfter):
        await callback.answer()
