"""Telegram Inline Mode handler (@Bot <url or query>) (TG-07, SMART-04)."""

import contextlib
import hashlib
import inspect
import secrets
from html import escape

from aiogram import Bot, Router
from aiogram.types import (
    ChosenInlineResult,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InlineQueryResultUnion,
    InputTextMessageContent,
)
from redis.asyncio import Redis

from bot.handlers.urls import extract_http_url
from core.cache.media_cache import TwoTierMediaCache
from core.contracts.media import OutputKind
from core.logging import get_logger
from core.providers.compatibility_registry import CompatibilityRegistry
from core.security.url_normalizer import normalize_url

router = Router(name="inline")
logger = get_logger("bot.inline")

_INLINE_BOT_USERNAME: str | None = None
_INLINE_URL_TOKENS: dict[str, str] = {}
_INLINE_TOKEN_TTL_SECONDS = 900


def _inline_id(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


async def _resolve_inline_bot_username(
    bot: Bot | None,
    explicit: str | None = None,
) -> str | None:
    global _INLINE_BOT_USERNAME
    if explicit and explicit.strip():
        return explicit.strip().lstrip("@")
    if _INLINE_BOT_USERNAME:
        return _INLINE_BOT_USERNAME
    if bot is None:
        return None
    get_me = getattr(bot, "get_me", None)
    if not callable(get_me):
        return None
    with contextlib.suppress(Exception):
        res = get_me()
        me = await res if inspect.isawaitable(res) else res
        uname = getattr(me, "username", None)
        if isinstance(uname, str) and uname.strip():
            _INLINE_BOT_USERNAME = uname.strip().lstrip("@")
            return _INLINE_BOT_USERNAME
    return None


async def _store_inline_url_token(url: str, redis_client: Redis | None = None) -> str:
    token = secrets.token_urlsafe(8)
    if redis_client is not None:
        with contextlib.suppress(Exception):
            await redis_client.set(f"inline:dl:{token}", url, ex=_INLINE_TOKEN_TTL_SECONDS)
            return token
    if len(_INLINE_URL_TOKENS) >= 1000:
        _INLINE_URL_TOKENS.clear()
    _INLINE_URL_TOKENS[token] = url
    return token


async def consume_inline_url_token(
    token: str,
    redis_client: Redis | None = None,
) -> str | None:
    """Resolve and consume a short-lived inline deep-link URL token."""
    cleaned = token.strip()
    if not cleaned:
        return None
    if redis_client is not None:
        with contextlib.suppress(Exception):
            val = await redis_client.get(f"inline:dl:{cleaned}")
            if isinstance(val, str) and val.strip():
                await redis_client.delete(f"inline:dl:{cleaned}")
                return val.strip()
    return _INLINE_URL_TOKENS.pop(cleaned, None)


@router.inline_query()
async def handle_inline_query(
    inline_query: InlineQuery,
    media_cache: TwoTierMediaCache | None = None,
    compat_registry: CompatibilityRegistry | None = None,
    bot_username: str | None = None,
    redis_client: Redis | None = None,
) -> None:
    """Serve instant cached media results or a deep-link extraction prompt."""
    query_text = inline_query.query.strip()
    url = extract_http_url(query_text)
    resolved_username = await _resolve_inline_bot_username(
        getattr(inline_query, "bot", None),
        explicit=bot_username,
    )
    bot_tag = f"@{resolved_username}" if resolved_username else "@Bot"

    if url is None:
        open_markup = (
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Open Bot", url=f"https://t.me/{resolved_username}")]
                ]
            )
            if resolved_username
            else None
        )
        await inline_query.answer(
            results=[
                InlineQueryResultArticle(
                    id="inline_help",
                    title="Paste a public media link",
                    description=f"Example: {bot_tag} https://example.com/video",
                    input_message_content=InputTextMessageContent(
                        message_text=(
                            "<b>Media Saveo Inline</b>\n"
                            f"<blockquote>Type <code>{escape(bot_tag)} &lt;url&gt;</code> "
                            "to fetch or download media.</blockquote>"
                        )
                    ),
                    reply_markup=open_markup,
                )
            ],
            cache_time=10,
            is_personal=True,
        )
        return

    try:
        norm = normalize_url(url)
    except ValueError:
        await inline_query.answer(
            results=[
                InlineQueryResultArticle(
                    id="inline_invalid",
                    title="Unsupported URL",
                    description="Only public HTTP/HTTPS links are supported.",
                    input_message_content=InputTextMessageContent(
                        message_text=(
                            "<b>Unsupported URL</b>\n"
                            "<blockquote>Only public HTTP/HTTPS links are supported.</blockquote>"
                        )
                    ),
                )
            ],
            cache_time=5,
            is_personal=True,
        )
        return

    results: list[InlineQueryResultUnion] = []
    if media_cache is not None:
        for sig in ("mp4_1080p", "mp4_720p", "mp4_480p", "mp3_audio", "image_best"):
            cached = await media_cache.get(url_hash=norm.url_hash, format_signature=sig)
            if cached is None:
                continue
            rid = _inline_id(f"{norm.url_hash}:{sig}")
            if cached.media_type == OutputKind.VIDEO_MP4.value:
                results.append(
                    InlineQueryResultCachedVideo(
                        id=rid,
                        video_file_id=cached.telegram_file_id,
                        title=f"Cached Video ({sig})",
                    )
                )
            elif cached.media_type in {OutputKind.AUDIO_MP3.value, OutputKind.AUDIO_M4A.value}:
                results.append(
                    InlineQueryResultCachedAudio(
                        id=rid,
                        audio_file_id=cached.telegram_file_id,
                    )
                )
            elif cached.media_type == OutputKind.IMAGE.value:
                results.append(
                    InlineQueryResultCachedPhoto(
                        id=rid,
                        photo_file_id=cached.telegram_file_id,
                        title="Cached Photo",
                    )
                )

    if not results:
        matched = compat_registry.match_url(norm.normalized_url) if compat_registry else None
        provider_label = matched.display_name if matched else "Supported Source"
        safe_host = escape(norm.host)
        deep_link = None
        if resolved_username:
            dl_token = await _store_inline_url_token(norm.normalized_url, redis_client)
            deep_link = f"https://t.me/{resolved_username}?start=dl_{dl_token}"
        markup = (
            InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="Open Bot to Extract", url=deep_link)]]
            )
            if deep_link
            else None
        )
        results.append(
            InlineQueryResultArticle(
                id=_inline_id(f"extract:{norm.url_hash}"),
                title=f"Extract from {provider_label}",
                description=f"Not cached yet ({norm.host}). Tap to download in bot.",
                input_message_content=InputTextMessageContent(
                    message_text=(
                        f"<b>Ready to extract</b>\n"
                        f"<blockquote>Source: <code>{safe_host}</code>\n"
                        "Tap below to open the bot and download (up to 2 GB).</blockquote>"
                    )
                ),
                reply_markup=markup,
            )
        )

    await inline_query.answer(results=results[:10], cache_time=15, is_personal=True)


@router.chosen_inline_result()
async def handle_chosen_inline_result(chosen: ChosenInlineResult) -> None:
    """Log inline result selection telemetry (zero secrets logged)."""
    logger.info(
        "chosen_inline_result",
        result_id=chosen.result_id,
        user_id=chosen.from_user.id,
    )
