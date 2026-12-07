"""Force-Join channel gate middleware with continuous re-lock on leave."""

import contextlib
import inspect
import re
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot
from aiogram.types import (
    CallbackQuery,
    InlineQuery,
    InlineQueryResultsButton,
    Message,
    TelegramObject,
)

from bot.keyboards.common import build_force_join_keyboard
from bot.middlewares.auth_admin import is_admin_user
from bot.services.force_join import ForceJoinService
from bot.services.telegram_retry import send_with_flood_guard
from bot.ui.messages import build_channel_locked_card
from bot.ui.stickers import send_optional_sticker

_GROUP_CHAT_TYPES = frozenset({"group", "supergroup"})


def _get_event_chat_type(event: TelegramObject) -> str | None:
    if isinstance(event, Message):
        raw = getattr(event.chat, "type", None)
        return str(raw).lower() if isinstance(raw, str) else None
    if isinstance(event, CallbackQuery):
        if event.message is not None:
            raw = getattr(event.message.chat, "type", None)
            return str(raw).lower() if isinstance(raw, str) else None
        return None
    if isinstance(event, InlineQuery):
        raw = getattr(event, "chat_type", None)
        return str(raw).lower() if isinstance(raw, str) else None
    return None


async def _record_pending_referral_from_start(
    event: Message,
    user_repo: Any,
) -> None:
    """Record pending referral attribution when a non-member hits /start <code>."""
    if user_repo is None or event.from_user is None:
        return
    raw_text = (getattr(event, "text", None) or "").strip()
    if not raw_text.lower().startswith("/start"):
        return
    parts = raw_text.split(maxsplit=1)
    if len(parts) < 2:
        return
    payload = parts[1].strip()
    if (
        not payload
        or payload.startswith("dl_")
        or payload in {"join", "extract"}
        or re.match(r"^aud_([A-Za-z0-9_-]{11})$", payload) is not None
    ):
        return
    with contextlib.suppress(Exception):
        upsert_fn = getattr(user_repo, "upsert_user", None)
        if callable(upsert_fn):
            res = upsert_fn(event.from_user.id, username=event.from_user.username)
            if inspect.isawaitable(res):
                await res
        attr_fn = getattr(user_repo, "attribute_referral", None)
        if callable(attr_fn):
            res2 = attr_fn(
                referred_user_id=event.from_user.id,
                referral_code=payload,
                verify_now=False,
            )
            if inspect.isawaitable(res2):
                await res2


class ForceJoinMiddleware(BaseMiddleware):
    """Outer middleware enforcing channel membership in DMs while bypassing groups."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        force_join: ForceJoinService | None = data.get("force_join_service")
        if force_join is None or not force_join.is_enabled:
            return await handler(event, data)

        # Group/supergroup chat messages/callbacks bypass DM force-join,
        # but InlineQuery (@bot <url>) always enforces strict user verification.
        if not isinstance(event, InlineQuery) and _get_event_chat_type(event) in _GROUP_CHAT_TYPES:
            return await handler(event, data)

        from_user = getattr(event, "from_user", None)
        user_id: int | None = from_user.id if from_user is not None else None
        if user_id is None:
            return await handler(event, data)

        admin_ids: list[int] = data.get("admin_user_ids") or []
        if is_admin_user(user_id, admin_ids):
            return await handler(event, data)

        # Allow the "I Joined — Verify" callback through so locked users can unlock.
        if isinstance(event, CallbackQuery) and event.data == "fj:verify":
            return await handler(event, data)

        bot: Bot | None = data.get("bot")
        if bot is None:
            return await handler(event, data)

        if isinstance(event, InlineQuery):
            user_repo = data.get("user_repo")
            if user_repo is not None:
                get_user_fn = getattr(user_repo, "get_user", None)
                if callable(get_user_fn):
                    res = get_user_fn(user_id)
                    existing_user = await res if inspect.isawaitable(res) else res
                    if existing_user is None:
                        await send_with_flood_guard(
                            lambda: event.answer(
                                results=[],
                                cache_time=1,
                                is_personal=True,
                                button=InlineQueryResultsButton(
                                    text="Start Bot & Join Channel",
                                    start_parameter="join",
                                ),
                            ),
                            scope="force_join_inline",
                            chat_id=user_id,
                            retry_once=False,
                        )
                        return None

        if await force_join.check_membership(bot, user_id):
            return await handler(event, data)

        # Preserve any /start <referral_code> as pending before locking the user.
        if isinstance(event, Message):
            await _record_pending_referral_from_start(event, data.get("user_repo"))

        # User is not a member (or left the channel): block and prompt to join.
        settings = data.get("settings")
        locked_sticker = getattr(settings, "sticker_locked_id", None) if settings else None
        locked_text = build_channel_locked_card(force_join.channel_url)
        locked_kb = build_force_join_keyboard(force_join.channel_url)

        if isinstance(event, Message):
            await send_optional_sticker(bot, chat_id=event.chat.id, sticker_id=locked_sticker)
            await send_with_flood_guard(
                lambda: event.answer(locked_text, reply_markup=locked_kb),
                scope="force_join_prompt",
                chat_id=event.chat.id,
                max_wait_seconds=5.0,
                retry_once=True,
            )
            return None

        if isinstance(event, CallbackQuery):
            await send_with_flood_guard(
                lambda: event.answer("Please join our channel to continue.", show_alert=True),
                scope="force_join_cb_ack",
                chat_id=user_id,
                retry_once=False,
            )
            if isinstance(event.message, Message):
                msg_target = event.message
                await send_with_flood_guard(
                    lambda: msg_target.answer(locked_text, reply_markup=locked_kb),
                    scope="force_join_prompt",
                    chat_id=msg_target.chat.id,
                    max_wait_seconds=5.0,
                    retry_once=True,
                )
            return None

        if isinstance(event, InlineQuery):
            await send_with_flood_guard(
                lambda: event.answer(
                    results=[],
                    cache_time=1,
                    is_personal=True,
                    button=InlineQueryResultsButton(
                        text="Join Channel to Use Bot",
                        start_parameter="join",
                    ),
                ),
                scope="force_join_inline",
                chat_id=user_id,
                retry_once=False,
            )
            return None

        return None
