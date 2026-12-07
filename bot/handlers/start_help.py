"""/start, /help, /referral, /withdraw, group @mention, Force-Join verify, and menu callbacks."""

import asyncio
import contextlib
import inspect
import re
from html import escape
from pathlib import Path
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import IS_MEMBER, IS_NOT_MEMBER, ChatMemberUpdatedFilter, Command, CommandStart
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineKeyboardMarkup, Message
from redis.asyncio import Redis

from bot.handlers.inline import consume_inline_url_token
from bot.handlers.urls import _process_url_intake
from bot.keyboards.common import (
    build_help_keyboard,
    build_limits_keyboard,
    build_referral_keyboard,
    build_start_keyboard,
    build_status_keyboard,
)
from bot.middlewares.auth_admin import is_admin_user
from bot.services.callback_store import CallbackStore
from bot.services.channel_logs import send_user_blocked_log, send_user_first_start_log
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
from database.repositories.user_repo import STARS_PER_REFERRAL, UserRepository

router = Router(name="start_help")

_WELCOME_BANNER_PATH = DEFAULT_WELCOME_BANNER_PATH
_YOUTUBE_AUDIO_DEEP_LINK_RE = re.compile(r"^aud_([A-Za-z0-9_-]{11})$")
_GROUP_CHAT_TYPES = frozenset({"group", "supergroup"})
_CACHED_BOT_USERNAME: str | None = None
_LAST_START_MSG_IDS: dict[int, int] = {}
_LAST_START_TTL_SECONDS = 172_800
_START_USER_LOCKS: dict[int, asyncio.Lock] = {}


def _get_start_user_lock(user_id: int) -> asyncio.Lock:
    if len(_START_USER_LOCKS) >= 4096:
        for k, lk in list(_START_USER_LOCKS.items()):
            if not lk.locked():
                _START_USER_LOCKS.pop(k, None)
    lock = _START_USER_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _START_USER_LOCKS[user_id] = lock
    return lock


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
) -> Message | None:
    """Send the welcome banner image with HTML caption, falling back to text if needed."""
    visual = resolve_welcome_banner(settings)
    return await send_visual_card(
        chat_id=chat_id,
        text=caption,
        reply_markup=reply_markup,
        visual=visual,
        message=message,
        bot=bot,
        redis_client=redis_client,
        cache_key="welcome_banner",
    )


async def _delete_previous_dm_start_message(
    *,
    bot: Bot | None,
    chat_id: int,
    user_id: int,
    redis_client: Redis | None,
) -> None:
    """Delete the user's previous bot /start message in private DM if known."""
    if bot is None:
        return
    prev_msg_id: int | None = None
    if redis_client is not None:
        with contextlib.suppress(Exception):
            raw = await redis_client.get(f"last_start_msg:{user_id}")
            if isinstance(raw, str) and raw.strip().isdigit():
                prev_msg_id = int(raw.strip())
    if prev_msg_id is None:
        prev_msg_id = _LAST_START_MSG_IDS.pop(user_id, None)
    else:
        _LAST_START_MSG_IDS.pop(user_id, None)

    if prev_msg_id is None:
        return
    del_fn = getattr(bot, "delete_message", None)
    if callable(del_fn):
        with contextlib.suppress(TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter):
            res = del_fn(chat_id=chat_id, message_id=prev_msg_id)
            if inspect.isawaitable(res):
                await res


async def _save_dm_start_message_id(
    *,
    user_id: int,
    sent_msg: Message | None,
    redis_client: Redis | None,
) -> None:
    """Persist the latest bot /start message ID for clean deletion on re-/start."""
    if sent_msg is None:
        return
    msg_id = getattr(sent_msg, "message_id", None)
    if not isinstance(msg_id, int) or msg_id <= 0:
        return
    if len(_LAST_START_MSG_IDS) >= 5000:
        _LAST_START_MSG_IDS.clear()
    _LAST_START_MSG_IDS[user_id] = msg_id
    if redis_client is not None:
        with contextlib.suppress(Exception):
            await redis_client.set(
                f"last_start_msg:{user_id}",
                str(msg_id),
                ex=_LAST_START_TTL_SECONDS,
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


async def _notify_referrer_verified(
    *,
    bot: Bot | None,
    referrer_id: int | None,
    referred_user_id: int,
    stars: int = STARS_PER_REFERRAL,
) -> None:
    """Send confirmation to the referrer when a referred user passes verification."""
    if bot is None or not referrer_id or stars <= 0:
        return
    send_fn = getattr(bot, "send_message", None)
    if not callable(send_fn):
        return
    text = (
        "🎉 <b>Referral Verified!</b>\n\n"
        f"<blockquote>User <code>{referred_user_id}</code> joined and verified.\n"
        f"<b>+{stars} ⭐</b> added to your balance.</blockquote>"
    )
    await send_with_flood_guard(
        lambda: send_fn(chat_id=referrer_id, text=text),
        scope="referral_verified",
        chat_id=referrer_id,
        retry_once=False,
    )


async def _try_attribute_referral(
    *,
    user_repo: UserRepository,
    referred_user_id: int,
    referral_code: str,
    verify_now: bool,
) -> tuple[bool, str]:
    attr_fn = getattr(user_repo, "attribute_referral", None)
    if not callable(attr_fn):
        return False, "unsupported"
    try:
        res = attr_fn(
            referred_user_id=referred_user_id,
            referral_code=referral_code,
            verify_now=verify_now,
        )
    except TypeError:
        res = attr_fn(
            referred_user_id=referred_user_id,
            referral_code=referral_code,
        )
    outcome = await res if inspect.isawaitable(res) else res
    if isinstance(outcome, tuple) and len(outcome) == 2:
        return bool(outcome[0]), str(outcome[1])
    return False, "error"


@router.message(CommandStart())
async def handle_start(
    message: Message,
    user_repo: UserRepository | None = None,
    settings: Settings | None = None,
    redis_client: Redis | None = None,
    force_join_service: ForceJoinService | None = None,
    job_service: BotJobService | None = None,
    callback_store: CallbackStore | None = None,
    bot_started_at: float | None = None,
) -> None:
    """Greet user, handle inline/referral deep links, and send welcome banner."""
    first_name: str | None = None
    is_group = str(getattr(message.chat, "type", "")).lower() in _GROUP_CHAT_TYPES
    bot = getattr(message, "bot", None)
    ref_status: str | None = None
    verified_referrer_id: int | None = None
    start_payload = _extract_start_payload(getattr(message, "text", None))

    is_new_user = False
    if message.from_user is not None:
        first_name = message.from_user.first_name
        if user_repo is not None:
            track_fn = getattr(user_repo, "upsert_user_track_new", None)
            if callable(track_fn) and (
                isinstance(user_repo, UserRepository) or inspect.iscoroutinefunction(track_fn)
            ):
                _, is_new_user = await track_fn(
                    message.from_user.id,
                    username=message.from_user.username,
                )
            else:
                await user_repo.upsert_user(
                    message.from_user.id,
                    username=message.from_user.username,
                )

    if start_payload and not is_group:
        aud_match = _YOUTUBE_AUDIO_DEEP_LINK_RE.match(start_payload)
        if aud_match is not None:
            yt_url = f"https://www.youtube.com/watch?v={aud_match.group(1)}"
            await _process_url_intake(
                message,
                raw_text=yt_url,
                prefer_audio=True,
                job_service=job_service,
                callback_store=callback_store,
                redis_client=redis_client,
                bot_started_at=bot_started_at,
                settings=settings,
            )
            return

    if start_payload and start_payload.startswith("dl_") and not is_group:
        inline_url = await consume_inline_url_token(start_payload[3:], redis_client)
        if inline_url:
            await _process_url_intake(
                message,
                raw_text=inline_url,
                prefer_audio=False,
                job_service=job_service,
                callback_store=callback_store,
                redis_client=redis_client,
                bot_started_at=bot_started_at,
                settings=settings,
            )
            return

    if (
        message.from_user is not None
        and user_repo is not None
        and start_payload
        and not is_group
        and start_payload not in {"join", "extract"}
        and not start_payload.startswith("dl_")
        and _YOUTUBE_AUDIO_DEEP_LINK_RE.match(start_payload) is None
    ):
        verify_now = True
        if force_join_service is not None and force_join_service.is_enabled:
            verify_now = (
                await force_join_service.check_membership(bot, message.from_user.id)
                if bot is not None
                else False
            )
        with contextlib.suppress(Exception):
            ok, status = await _try_attribute_referral(
                user_repo=user_repo,
                referred_user_id=message.from_user.id,
                referral_code=start_payload,
                verify_now=verify_now,
            )
            if ok:
                ref_status = status
                if status == "attributed":
                    stats_fn = getattr(user_repo, "get_referral_stats", None)
                    if callable(stats_fn):
                        st_res = stats_fn(message.from_user.id)
                        st = await st_res if inspect.isawaitable(st_res) else st_res
                        if isinstance(st, dict):
                            raw_rid = st.get("referred_by_user_id")
                            if isinstance(raw_rid, int):
                                verified_referrer_id = raw_rid

    if not is_group:
        welcome_sticker = getattr(settings, "sticker_welcome_id", None) if settings else None
        await send_optional_sticker(bot, chat_id=message.chat.id, sticker_id=welcome_sticker)

    bot_username = await _resolve_bot_username(bot)
    start_kb = build_start_keyboard(bot_username)
    caption = build_start_message(first_name)
    if ref_status == "attributed" and len(caption) + 72 <= 1024:
        caption = (
            f"{caption}\n\n"
            f"🎁 <i>Referral verified! Your inviter earned +{STARS_PER_REFERRAL} ⭐.</i>"
        )
    elif ref_status == "pending" and len(caption) + 84 <= 1024:
        caption = (
            f"{caption}\n\n"
            "⏳ <i>Referral linked — join our channel to verify &amp; award +2 ⭐!</i>"
        )

    if message.from_user is not None and not is_group:
        async with _get_start_user_lock(message.from_user.id):
            await _delete_previous_dm_start_message(
                bot=bot,
                chat_id=message.chat.id,
                user_id=message.from_user.id,
                redis_client=redis_client,
            )
            tasks: list[Any] = [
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
                    reply_markup=start_kb,
                    message=message,
                    bot=bot,
                    settings=settings,
                    redis_client=redis_client,
                ),
            ]
            if verified_referrer_id is not None:
                tasks.append(
                    _notify_referrer_verified(
                        bot=bot,
                        referrer_id=verified_referrer_id,
                        referred_user_id=message.from_user.id,
                    )
                )
            user_log_ch = getattr(settings, "user_log_channel_id", None) if settings else None
            if is_new_user and user_log_ch:
                ref_id: int | None = verified_referrer_id
                ref_uname: str | None = None
                if ref_id is None and user_repo is not None:
                    with contextlib.suppress(Exception):
                        st_fn = getattr(user_repo, "get_referral_stats", None)
                        if callable(st_fn):
                            st_res = st_fn(message.from_user.id)
                            st = await st_res if inspect.isawaitable(st_res) else st_res
                            if (
                                isinstance(st, dict)
                                and isinstance(st.get("referred_by_user_id"), int)
                            ):
                                ref_id = st["referred_by_user_id"]
                if ref_id is not None and user_repo is not None:
                    with contextlib.suppress(Exception):
                        ref_user = await user_repo.get_user(ref_id)
                        if ref_user is not None:
                            ref_uname = getattr(ref_user, "username", None)
                tasks.append(
                    send_user_first_start_log(
                        bot=bot,
                        channel_id=user_log_ch,
                        user_id=message.from_user.id,
                        username=message.from_user.username,
                        display_name=first_name,
                        referrer_id=ref_id,
                        referrer_username=ref_uname,
                        referrer_code=start_payload if ref_id is not None else None,
                    )
                )
            results = await asyncio.gather(*tasks)
            sent_welcome = results[1] if len(results) > 1 else None
            await _save_dm_start_message_id(
                user_id=message.from_user.id,
                sent_msg=sent_welcome,
                redis_client=redis_client,
            )
    else:
        await _send_welcome_card(
            chat_id=message.chat.id,
            caption=caption,
            reply_markup=start_kb,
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
    user_repo: UserRepository | None = None,
) -> None:
    """Track group membership and send welcome banner card when added to a group."""
    chat_type = str(getattr(event.chat, "type", "")).lower()
    if chat_type not in _GROUP_CHAT_TYPES:
        return

    group_title = getattr(event.chat, "title", None)
    if user_repo is not None:
        upsert_grp = getattr(user_repo, "upsert_group_chat", None)
        if callable(upsert_grp):
            with contextlib.suppress(Exception):
                res = upsert_grp(
                    chat_id=event.chat.id,
                    title=group_title,
                    chat_type=chat_type,
                    is_active=True,
                )
                if inspect.isawaitable(res):
                    await res

    caption = build_start_message()
    if group_title:
        caption = f"🏠 <b>{escape(group_title)}</b>\n\n{caption}"
        if len(caption) > 1024:
            caption = caption[:1021] + "..."

    bot = getattr(event, "bot", None)
    bot_username = await _resolve_bot_username(bot)
    await _send_welcome_card(
        chat_id=event.chat.id,
        caption=caption,
        reply_markup=build_start_keyboard(bot_username),
        bot=bot,
        settings=settings,
        redis_client=redis_client,
    )


@router.my_chat_member(ChatMemberUpdatedFilter(IS_MEMBER >> IS_NOT_MEMBER))
async def handle_user_blocked_bot(
    event: ChatMemberUpdated,
    settings: Settings | None = None,
    user_repo: UserRepository | None = None,
) -> None:
    """Log private-chat bot blocks and mark removed groups as inactive."""
    chat_type = str(getattr(event.chat, "type", "")).lower()
    new_status = getattr(event.new_chat_member, "status", None)
    if new_status not in {ChatMemberStatus.KICKED, ChatMemberStatus.LEFT, "kicked", "left"}:
        return

    if chat_type in _GROUP_CHAT_TYPES:
        if user_repo is not None:
            mark_fn = getattr(user_repo, "mark_group_inactive", None)
            if callable(mark_fn):
                with contextlib.suppress(Exception):
                    res = mark_fn(chat_id=event.chat.id)
                    if inspect.isawaitable(res):
                        await res
        return

    if chat_type != "private":
        return
    user_log_ch = getattr(settings, "user_log_channel_id", None) if settings else None
    if not user_log_ch:
        return
    user_obj = getattr(event, "from_user", None)
    if user_obj is None:
        return
    await send_user_blocked_log(
        bot=getattr(event, "bot", None),
        channel_id=user_log_ch,
        user_id=user_obj.id,
        username=getattr(user_obj, "username", None),
        display_name=getattr(user_obj, "first_name", None),
    )


@router.message(
    F.chat.type.in_({"group", "supergroup"}),
    ~F.text.startswith("/"),
    ~(F.text.contains("://") | F.caption.contains("://")),
)
async def handle_group_mention(
    message: Message,
    settings: Settings | None = None,
    redis_client: Redis | None = None,
    user_repo: UserRepository | None = None,
) -> None:
    """Activate cleanly when a user tags @botusername in a group without a URL."""
    bot = getattr(message, "bot", None)
    bot_username = await _resolve_bot_username(bot)
    if not bot_username:
        return
    raw = (message.text or message.caption or "").lower()
    if f"@{bot_username.lower()}" not in raw:
        return

    if user_repo is not None:
        upsert_grp = getattr(user_repo, "upsert_group_chat", None)
        if callable(upsert_grp):
            with contextlib.suppress(Exception):
                res = upsert_grp(
                    chat_id=message.chat.id,
                    title=getattr(message.chat, "title", None),
                    chat_type=str(getattr(message.chat, "type", "group")).lower(),
                    is_active=True,
                )
                if inspect.isawaitable(res):
                    await res

    first_name = message.from_user.first_name if message.from_user else None
    await _send_welcome_card(
        chat_id=message.chat.id,
        caption=build_start_message(first_name),
        reply_markup=build_start_keyboard(bot_username),
        message=message,
        bot=bot,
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
            "star_balance": 0,
            "pending_withdrawals": 0,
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
        star_balance=int(stats.get("star_balance", 0)),
        pending_withdrawals=int(stats.get("pending_withdrawals", 0)),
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
    """Display personal referral link, stars balance, and withdrawal button."""
    uid = message.from_user.id if message.from_user else None
    text, markup = await _build_referral_view(
        user_id=uid,
        bot=getattr(message, "bot", None),
        user_repo=user_repo,
        settings=settings,
    )
    await message.answer(text=text, reply_markup=markup)


@router.message(Command("withdraw"))
async def handle_withdraw(
    message: Message,
    user_repo: UserRepository | None = None,
) -> None:
    """Submit a star withdrawal request (minimum 15 stars)."""
    if message.from_user is None or user_repo is None:
        await message.answer("⚠️ Withdrawal service unavailable.")
        return
    parts = (message.text or "").strip().split(maxsplit=1)
    amount: int | None = None
    if len(parts) > 1 and parts[1].strip():
        if not parts[1].strip().isdigit():
            await message.answer("⚠️ Usage: <code>/withdraw [amount]</code> (min 15 ⭐)")
            return
        amount = int(parts[1].strip())

    ok, detail, _ = await user_repo.create_star_withdrawal(
        user_id=message.from_user.id,
        amount_stars=amount,
    )
    icon = "✅" if ok else "⚠️"
    await message.answer(
        f"{icon} <b>Star Withdrawal</b>\n\n<blockquote>{escape(detail)}</blockquote>"
    )


@router.callback_query(F.data == "ref:withdraw")
async def handle_referral_withdraw_callback(
    callback: CallbackQuery,
    user_repo: UserRepository | None = None,
    settings: Settings | None = None,
) -> None:
    """Create a star withdrawal request from the Invite & Earn card."""
    if callback.from_user is None or user_repo is None:
        with contextlib.suppress(TelegramBadRequest, TelegramRetryAfter):
            await callback.answer("Withdrawal unavailable.", show_alert=True)
        return

    ok, detail, _ = await user_repo.create_star_withdrawal(
        user_id=callback.from_user.id,
        amount_stars=None,
    )
    with contextlib.suppress(TelegramBadRequest, TelegramRetryAfter):
        await callback.answer(detail, show_alert=not ok)

    if ok and isinstance(callback.message, Message):
        text, markup = await _build_referral_view(
            user_id=callback.from_user.id,
            bot=callback.bot,
            user_repo=user_repo,
            settings=settings,
        )
        await safe_edit_message(callback.message, text, reply_markup=markup)


@router.callback_query(F.data == "fj:verify")
async def handle_force_join_verify(
    callback: CallbackQuery,
    force_join_service: ForceJoinService | None = None,
    user_repo: UserRepository | None = None,
) -> None:
    """Re-verify channel membership on 'I Joined' click and complete pending referrals."""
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

    referral_verified_msg = ""
    if user_repo is not None:
        complete_fn = getattr(user_repo, "complete_pending_referral", None)
        if callable(complete_fn):
            with contextlib.suppress(Exception):
                res = complete_fn(referred_user_id=callback.from_user.id)
                outcome = await res if inspect.isawaitable(res) else res
                if isinstance(outcome, tuple) and len(outcome) == 3 and outcome[0] is True:
                    _, referrer_id, stars = outcome
                    await _notify_referrer_verified(
                        bot=callback.bot,
                        referrer_id=referrer_id,
                        referred_user_id=callback.from_user.id,
                        stars=int(stars),
                    )
                    referral_verified_msg = (
                        f"\n\n🎁 <i>Referral verified! Your inviter earned +{stars} ⭐.</i>"
                    )

    if isinstance(callback.message, Message):
        first_name = callback.from_user.first_name
        bot_username = await _resolve_bot_username(callback.bot)
        await safe_edit_message(
            callback.message,
            f"{build_start_message(first_name)}{referral_verified_msg}",
            reply_markup=build_start_keyboard(bot_username),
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
        bot_username = await _resolve_bot_username(callback.bot)
        markup = build_start_keyboard(bot_username)
    else:
        with contextlib.suppress(TelegramBadRequest, TelegramRetryAfter):
            await callback.answer("Unknown menu action.", show_alert=False)
        return

    await safe_edit_message(callback.message, text, reply_markup=markup)
    with contextlib.suppress(TelegramBadRequest, TelegramRetryAfter):
        await callback.answer()
