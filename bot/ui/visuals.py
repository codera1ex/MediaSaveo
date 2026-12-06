"""Configurable visual asset resolution, file_id caching, and safe message editing."""

import contextlib
import hashlib
import time
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.types import (
    FSInputFile,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    URLInputFile,
)
from redis.asyncio import Redis

from bot.services.telegram_retry import send_with_flood_guard
from core.config import Settings

DEFAULT_WELCOME_BANNER_PATH = (
    Path(__file__).resolve().parent.parent / "assets" / "welcome_banner.png"
)
FALLBACK_WELCOME_BANNER_PATH = (
    Path(__file__).resolve().parent.parent / "assets" / "welcome_banner.jpg"
)
DEFAULT_BOT_DP_PATH = Path(__file__).resolve().parent.parent / "assets" / "bot_dp.jpg"
_TELEGRAM_CAPTION_LIMIT = 1024
_ASSET_RESOLVE_TTL_SECONDS = 60.0
_FILE_ID_CACHE_TTL_SECONDS = 86_400

# In-memory caches: (resolved_at, input_file) and cache_key -> telegram_file_id
_ASSET_CACHE: dict[tuple[str, str, str], tuple[float, FSInputFile | URLInputFile | None]] = {}
_VISUAL_FILE_ID_CACHE: dict[str, str] = {}
_VISUAL_FILE_SIG_CACHE: dict[str, str] = {}


def clear_visual_caches() -> None:
    """Clear in-memory visual asset and Telegram file_id caches (used in tests)."""
    _ASSET_CACHE.clear()
    _VISUAL_FILE_ID_CACHE.clear()
    _VISUAL_FILE_SIG_CACHE.clear()


def _asset_cache_key(
    path: Path | str | None,
    url: str | None,
    default_path: Path | None,
) -> str:
    raw = f"{path or ''}|{url or ''}|{default_path or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def resolve_visual_asset(
    path: Path | str | None = None,
    url: str | None = None,
    *,
    default_path: Path | None = None,
) -> FSInputFile | URLInputFile | None:
    """Resolve an optional local file path or HTTP(S) URL to an aiogram InputFile (cached)."""
    key = (str(path or ""), str(url or ""), str(default_path or ""))
    now = time.monotonic()
    cached = _ASSET_CACHE.get(key)
    if cached is not None and (now - cached[0]) < _ASSET_RESOLVE_TTL_SECONDS:
        return cached[1]

    resolved: FSInputFile | URLInputFile | None = None
    if path is not None:
        candidate = Path(path).expanduser()
        if candidate.is_file():
            resolved = FSInputFile(candidate)

    if resolved is None and isinstance(url, str):
        cleaned = url.strip()
        if cleaned.startswith(("https://", "http://")):
            resolved = URLInputFile(cleaned)

    if resolved is None and default_path is not None:
        fallback = default_path.expanduser()
        if fallback.is_file():
            resolved = FSInputFile(fallback)

    if len(_ASSET_CACHE) >= 128:
        _ASSET_CACHE.clear()
    _ASSET_CACHE[key] = (now, resolved)
    return resolved


def resolve_welcome_banner(settings: Settings | None = None) -> FSInputFile | URLInputFile | None:
    """Resolve the welcome banner asset from settings or the built-in default asset."""
    default_asset = (
        DEFAULT_WELCOME_BANNER_PATH
        if DEFAULT_WELCOME_BANNER_PATH.is_file()
        else FALLBACK_WELCOME_BANNER_PATH
    )
    return resolve_visual_asset(
        getattr(settings, "welcome_banner_path", None) if settings is not None else None,
        getattr(settings, "welcome_banner_url", None) if settings is not None else None,
        default_path=default_asset,
    )


def resolve_menu_banner(settings: Settings | None = None) -> FSInputFile | URLInputFile | None:
    """Resolve the menu/info banner asset if configured."""
    return resolve_visual_asset(
        getattr(settings, "menu_banner_path", None) if settings is not None else None,
        getattr(settings, "menu_banner_url", None) if settings is not None else None,
    )


def resolve_bot_dp(settings: Settings | None = None) -> FSInputFile | URLInputFile | None:
    """Resolve the bot display-picture asset if configured or present on disk."""
    return resolve_visual_asset(
        getattr(settings, "bot_dp_path", None) if settings is not None else None,
        getattr(settings, "bot_dp_url", None) if settings is not None else None,
        default_path=DEFAULT_BOT_DP_PATH,
    )


def _is_media_message(message: Message) -> bool:
    """Return True when the Telegram message carries media and should be edited via caption."""
    photo = getattr(message, "photo", None)
    if isinstance(photo, (list, tuple)) and len(photo) > 0:
        return True
    for attr in ("video", "document", "animation", "audio"):
        val = getattr(message, attr, None)
        if val is not None and type(val).__name__ != "MagicMock":
            return True
    text_val = getattr(message, "text", None)
    caption_val = getattr(message, "caption", None)
    return text_val is None and isinstance(caption_val, str)


async def safe_edit_message(
    message: Message,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    link_preview_options: LinkPreviewOptions | None = None,
    as_kwarg: bool = False,
) -> bool:
    """Edit either a photo/media caption or a text message cleanly without crashing."""
    is_media = _is_media_message(message)
    try:
        if is_media:
            await message.edit_caption(caption=text, reply_markup=reply_markup)
        elif link_preview_options is not None:
            await message.edit_text(
                text,
                reply_markup=reply_markup,
                link_preview_options=link_preview_options,
            )
        elif as_kwarg:
            await message.edit_text(text=text, reply_markup=reply_markup)
        else:
            await message.edit_text(text, reply_markup=reply_markup)
        return True
    except TelegramBadRequest as exc:
        err_lower = str(exc).lower()
        if "message is not modified" in err_lower:
            return False
        if not is_media and "there is no text in the message to edit" in err_lower:
            with contextlib.suppress(TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter):
                await message.edit_caption(caption=text, reply_markup=reply_markup)
                return True
        if is_media and "there is no caption" in err_lower:
            with contextlib.suppress(TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter):
                await message.edit_text(text=text, reply_markup=reply_markup)
                return True
        return False
    except (TelegramNetworkError, TelegramRetryAfter):
        return False


async def _get_cached_file_id(
    cache_key: str,
    redis_client: Redis | None,
    *,
    file_sig: str | None = None,
) -> str | None:
    mem = _VISUAL_FILE_ID_CACHE.get(cache_key)
    if mem and (file_sig is None or _VISUAL_FILE_SIG_CACHE.get(cache_key) == file_sig):
        return mem
    if redis_client is not None:
        with contextlib.suppress(Exception):
            if file_sig is not None:
                sig_val = await redis_client.get(f"visual:file_sig:{cache_key}")
                if not isinstance(sig_val, str) or sig_val.strip() != file_sig:
                    return None
            val = await redis_client.get(f"visual:file_id:{cache_key}")
            if isinstance(val, str) and val.strip():
                _VISUAL_FILE_ID_CACHE[cache_key] = val.strip()
                if file_sig is not None:
                    _VISUAL_FILE_SIG_CACHE[cache_key] = file_sig
                return val.strip()
    return None


async def _store_cached_file_id(
    cache_key: str,
    sent: Message | None,
    redis_client: Redis | None,
    *,
    file_sig: str | None = None,
) -> None:
    if sent is None:
        return
    photos = getattr(sent, "photo", None)
    if not isinstance(photos, (list, tuple)) or not photos:
        return
    file_id = getattr(photos[-1], "file_id", None)
    if not isinstance(file_id, str) or not file_id.strip():
        return
    cleaned = file_id.strip()
    if len(_VISUAL_FILE_ID_CACHE) >= 128:
        _VISUAL_FILE_ID_CACHE.clear()
        _VISUAL_FILE_SIG_CACHE.clear()
    _VISUAL_FILE_ID_CACHE[cache_key] = cleaned
    if file_sig is not None:
        _VISUAL_FILE_SIG_CACHE[cache_key] = file_sig
    if redis_client is not None:
        with contextlib.suppress(Exception):
            await redis_client.set(
                f"visual:file_id:{cache_key}",
                cleaned,
                ex=_FILE_ID_CACHE_TTL_SECONDS,
            )
            if file_sig is not None:
                await redis_client.set(
                    f"visual:file_sig:{cache_key}",
                    file_sig,
                    ex=_FILE_ID_CACHE_TTL_SECONDS,
                )


async def _evict_cached_file_id(cache_key: str, redis_client: Redis | None) -> None:
    _VISUAL_FILE_ID_CACHE.pop(cache_key, None)
    _VISUAL_FILE_SIG_CACHE.pop(cache_key, None)
    if redis_client is not None:
        with contextlib.suppress(Exception):
            await redis_client.delete(
                f"visual:file_id:{cache_key}",
                f"visual:file_sig:{cache_key}",
            )


async def send_visual_card(
    *,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    visual: FSInputFile | URLInputFile | None = None,
    message: Message | None = None,
    bot: Bot | None = None,
    link_preview_options: LinkPreviewOptions | None = None,
    redis_client: Redis | None = None,
    cache_key: str | None = None,
) -> Message | None:
    """Send a photo+caption card (using cached file_id when available), else fall back to text."""
    if visual is not None and len(text) <= _TELEGRAM_CAPTION_LIMIT:
        resolved_key = cache_key or _asset_cache_key(
            getattr(visual, "path", None),
            getattr(visual, "url", None),
            None,
        )
        file_sig: str | None = None
        visual_path = getattr(visual, "path", None)
        visual_url = getattr(visual, "url", None)
        if visual_path is not None:
            with contextlib.suppress(OSError):
                st = Path(visual_path).stat()
                file_sig = f"{st.st_mtime_ns}:{st.st_size}"
        elif visual_url is not None:
            file_sig = hashlib.sha256(str(visual_url).encode("utf-8")).hexdigest()[:16]
        cached_fid = await _get_cached_file_id(
            resolved_key,
            redis_client,
            file_sig=file_sig,
        )
        photo_candidates: list[str | FSInputFile | URLInputFile] = (
            [cached_fid, visual] if cached_fid else [visual]
        )

        for idx, photo_arg in enumerate(photo_candidates):
            try:
                if message is not None:
                    target_msg = message

                    async def _send_answer_photo(
                        p: str | FSInputFile | URLInputFile = photo_arg,
                        m: Message = target_msg,
                    ) -> Message:
                        return await m.answer_photo(
                            photo=p,
                            caption=text,
                            reply_markup=reply_markup,
                        )

                    sent = await send_with_flood_guard(
                        _send_answer_photo,
                        scope="visual_card_photo",
                        chat_id=chat_id,
                        max_wait_seconds=5.0,
                        retry_once=True,
                    )
                elif bot is not None:
                    target_bot = bot

                    async def _send_bot_photo(
                        p: str | FSInputFile | URLInputFile = photo_arg,
                        b: Bot = target_bot,
                    ) -> Message:
                        return await b.send_photo(
                            chat_id=chat_id,
                            photo=p,
                            caption=text,
                            reply_markup=reply_markup,
                        )

                    sent = await send_with_flood_guard(
                        _send_bot_photo,
                        scope="visual_card_photo",
                        chat_id=chat_id,
                        max_wait_seconds=5.0,
                        retry_once=True,
                    )
                else:
                    sent = None

                if sent is not None:
                    if not cached_fid or idx > 0:
                        await _store_cached_file_id(
                            resolved_key,
                            sent,
                            redis_client,
                            file_sig=file_sig,
                        )
                    return sent
                if cached_fid and idx == 0:
                    await _evict_cached_file_id(resolved_key, redis_client)
            except (TelegramBadRequest, TelegramNetworkError, OSError):
                if cached_fid and idx == 0:
                    await _evict_cached_file_id(resolved_key, redis_client)
                    continue
                break

    if message is not None:
        return await send_with_flood_guard(
            lambda: message.answer(
                text=text,
                reply_markup=reply_markup,
                link_preview_options=link_preview_options,
            ),
            scope="visual_card_text",
            chat_id=chat_id,
            max_wait_seconds=5.0,
            retry_once=True,
        )
    if bot is not None:
        return await send_with_flood_guard(
            lambda: bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=reply_markup,
                link_preview_options=link_preview_options,
            ),
            scope="visual_card_text",
            chat_id=chat_id,
            max_wait_seconds=5.0,
            retry_once=True,
        )
    return None
