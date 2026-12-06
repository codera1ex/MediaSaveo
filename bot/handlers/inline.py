"""Telegram Inline Mode handler (@Bot <url or query>) with strict gating & same-chat delivery."""

import asyncio
import contextlib
import hashlib
import inspect
import json
import secrets
from html import escape
from pathlib import Path
from typing import Any

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.types import (
    ChosenInlineResult,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InlineQueryResultsButton,
    InlineQueryResultUnion,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    InputTextMessageContent,
)
from redis.asyncio import Redis

from bot.handlers.urls import extract_http_url
from bot.middlewares.auth_admin import is_admin_user
from bot.services.channel_logs import send_download_log
from bot.services.force_join import ForceJoinService
from bot.services.job_facade import BotJobService
from bot.ui.messages import build_channel_locked_card, build_error_card
from bot.ui.progress import PLEASE_WAIT_TEXT
from core.cache.media_cache import CachedMediaEntry, TwoTierMediaCache
from core.config import Settings
from core.contracts.media import DiscoveryCountKind, OutputKind, ProcessingRequest
from core.errors.taxonomy import ErrorCode, MediaSaveoError, get_user_safe_message
from core.logging import get_logger
from core.processing.workspace import JobWorkspace, resolve_fast_temp_root
from core.providers.compatibility_registry import CompatibilityRegistry
from core.providers.format_normalizer import select_group_auto_format
from core.providers.registry import ProviderRegistry
from core.providers.source_classifier import build_delivery_caption, classify_source
from core.security.url_normalizer import normalize_url
from database.repositories.user_repo import UserRepository

router = Router(name="inline")
logger = get_logger("bot.inline")

_INLINE_BOT_USERNAME: str | None = None
_INLINE_URL_TOKENS: dict[str, str] = {}
_CHOSEN_INLINE_TARGETS: dict[str, tuple[str, int]] = {}
_BG_INLINE_TASKS: set[asyncio.Task[Any]] = set()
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


async def _store_chosen_target(
    result_id: str,
    *,
    url: str,
    user_id: int,
    redis_client: Redis | None = None,
) -> None:
    if redis_client is not None:
        with contextlib.suppress(Exception):
            await redis_client.set(
                f"inline:chosen:{result_id}",
                json.dumps({"url": url, "user_id": user_id}),
                ex=_INLINE_TOKEN_TTL_SECONDS,
            )
            return
    if len(_CHOSEN_INLINE_TARGETS) >= 1000:
        _CHOSEN_INLINE_TARGETS.clear()
    _CHOSEN_INLINE_TARGETS[result_id] = (url, user_id)


async def _pop_chosen_target(
    result_id: str,
    redis_client: Redis | None = None,
) -> tuple[str, int] | None:
    if redis_client is not None:
        with contextlib.suppress(Exception):
            raw = await redis_client.get(f"inline:chosen:{result_id}")
            if isinstance(raw, str) and raw.strip():
                await redis_client.delete(f"inline:chosen:{result_id}")
                data = json.loads(raw)
                return str(data["url"]), int(data["user_id"])
    return _CHOSEN_INLINE_TARGETS.pop(result_id, None)


async def _check_inline_access(
    *,
    user_id: int | None,
    bot: Bot | None,
    user_repo: UserRepository | None,
    force_join_service: ForceJoinService | None,
    admin_user_ids: list[int] | None,
) -> tuple[bool, str]:
    """Verify user has started the bot AND is a member of the required channel."""
    if user_id is None:
        return False, "Start Bot & Join Channel"
    if is_admin_user(user_id, admin_user_ids or []):
        return True, ""

    if user_repo is not None:
        get_user_fn = getattr(user_repo, "get_user", None)
        if callable(get_user_fn):
            res = get_user_fn(user_id)
            existing = await res if inspect.isawaitable(res) else res
            if existing is None:
                return False, "Start Bot & Join Channel"

    if force_join_service is not None and force_join_service.is_enabled:
        if bot is None:
            return False, "Join Channel to Use Inline"
        is_member = await force_join_service.check_membership(bot, user_id)
        if not is_member:
            return False, "Join Channel to Use Inline"

    return True, ""


@router.inline_query()
async def handle_inline_query(
    inline_query: InlineQuery,
    media_cache: TwoTierMediaCache | None = None,
    compat_registry: CompatibilityRegistry | None = None,
    bot_username: str | None = None,
    redis_client: Redis | None = None,
    user_repo: UserRepository | None = None,
    force_join_service: ForceJoinService | None = None,
    admin_user_ids: list[int] | None = None,
) -> None:
    """Serve instant cached media or same-chat extraction after strict /start + channel gate."""
    from_user = getattr(inline_query, "from_user", None)
    user_id = getattr(from_user, "id", None) if from_user is not None else None
    bot = getattr(inline_query, "bot", None)

    allowed, gate_label = await _check_inline_access(
        user_id=user_id,
        bot=bot,
        user_repo=user_repo,
        force_join_service=force_join_service,
        admin_user_ids=admin_user_ids,
    )
    if not allowed:
        await inline_query.answer(
            results=[],
            cache_time=1,
            is_personal=True,
            button=InlineQueryResultsButton(
                text=gate_label,
                start_parameter="join",
            ),
        )
        return

    query_text = inline_query.query.strip()
    url = extract_http_url(query_text)
    resolved_username = await _resolve_inline_bot_username(bot, explicit=bot_username)
    bot_tag = f"@{resolved_username}" if resolved_username else "@Bot"

    if url is None:
        open_markup = (
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🤖 Open Bot",
                            url=f"https://t.me/{resolved_username}",
                        )
                    ]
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
                            "to download media directly in this chat.</blockquote>"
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
                        message_text=build_error_card("Only public HTTP/HTTPS links are supported.")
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
        rid = _inline_id(f"extract:{norm.url_hash}:{user_id or 0}")
        await _store_chosen_target(
            rid,
            url=norm.normalized_url,
            user_id=int(user_id or 0),
            redis_client=redis_client,
        )
        # Temporary button ensures Telegram sends inline_message_id in ChosenInlineResult.
        prep_markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="⏳ Preparing...", callback_data="cb:noop")]
            ]
        )
        results.append(
            InlineQueryResultArticle(
                id=rid,
                title=f"Extract from {provider_label}",
                description=f"Tap to download in this chat ({safe_host}).",
                input_message_content=InputTextMessageContent(message_text=PLEASE_WAIT_TEXT),
                reply_markup=prep_markup,
            )
        )

    await inline_query.answer(results=results[:10], cache_time=15, is_personal=True)


async def _upload_temp_for_file_id(
    *,
    bot: Bot,
    staging_chat_id: int,
    file_path: Path,
    output_kind: OutputKind,
    caption: str,
) -> tuple[str, str, str]:
    """Upload file to a staging chat to obtain a reusable Telegram file_id, then clean up."""
    input_file = FSInputFile(file_path)
    if output_kind == OutputKind.VIDEO_MP4:
        sent = await bot.send_video(
            chat_id=staging_chat_id,
            video=input_file,
            caption=caption,
            supports_streaming=True,
        )
        fid = sent.video.file_id if sent.video else ""
        uid = sent.video.file_unique_id if sent.video else ""
        media_kind = OutputKind.VIDEO_MP4.value
    elif output_kind in {OutputKind.AUDIO_MP3, OutputKind.AUDIO_M4A}:
        sent = await bot.send_audio(chat_id=staging_chat_id, audio=input_file, caption=caption)
        fid = sent.audio.file_id if sent.audio else ""
        uid = sent.audio.file_unique_id if sent.audio else ""
        media_kind = output_kind.value
    elif output_kind == OutputKind.IMAGE:
        sent = await bot.send_photo(chat_id=staging_chat_id, photo=input_file, caption=caption)
        fid = sent.photo[-1].file_id if sent.photo else ""
        uid = sent.photo[-1].file_unique_id if sent.photo else ""
        media_kind = OutputKind.IMAGE.value
    else:
        sent = await bot.send_document(
            chat_id=staging_chat_id,
            document=input_file,
            caption=caption,
        )
        fid = sent.document.file_id if sent.document else ""
        uid = sent.document.file_unique_id if sent.document else ""
        media_kind = OutputKind.DOCUMENT.value

    with contextlib.suppress(TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter):
        await bot.delete_message(chat_id=staging_chat_id, message_id=sent.message_id)
    return fid, uid, media_kind


def _build_input_media(
    *,
    media_type: str,
    file_id: str,
    caption: str,
) -> InputMediaVideo | InputMediaAudio | InputMediaPhoto | InputMediaDocument:
    if media_type == OutputKind.VIDEO_MP4.value:
        return InputMediaVideo(media=file_id, caption=caption, supports_streaming=True)
    if media_type in {OutputKind.AUDIO_MP3.value, OutputKind.AUDIO_M4A.value}:
        return InputMediaAudio(media=file_id, caption=caption)
    if media_type == OutputKind.IMAGE.value:
        return InputMediaPhoto(media=file_id, caption=caption)
    return InputMediaDocument(media=file_id, caption=caption)


async def _process_chosen_inline_extraction(
    *,
    chosen: ChosenInlineResult,
    url: str,
    job_service: BotJobService | None,
    media_cache: TwoTierMediaCache | None,
    user_repo: UserRepository | None,
    force_join_service: ForceJoinService | None,
    admin_user_ids: list[int] | None,
    settings: Settings | None,
) -> None:
    """Extract media and edit the inline message in-place in the same chat."""
    bot = getattr(chosen, "bot", None)
    inline_msg_id = getattr(chosen, "inline_message_id", None)
    if bot is None or not inline_msg_id:
        return

    allowed, _ = await _check_inline_access(
        user_id=chosen.from_user.id,
        bot=bot,
        user_repo=user_repo,
        force_join_service=force_join_service,
        admin_user_ids=admin_user_ids,
    )
    if not allowed:
        ch_url = force_join_service.channel_url if force_join_service else None
        with contextlib.suppress(TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter):
            await bot.edit_message_text(
                inline_message_id=inline_msg_id,
                text=build_channel_locked_card(ch_url),
                reply_markup=None,
            )
        return

    registry = getattr(job_service, "_registry", None)
    if not isinstance(registry, ProviderRegistry):
        with contextlib.suppress(TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter):
            await bot.edit_message_text(
                inline_message_id=inline_msg_id,
                text=build_error_card("Inline extraction is currently unavailable."),
                reply_markup=None,
            )
        return

    norm = normalize_url(url)
    source_cls = classify_source(norm.normalized_url)
    temp_root = resolve_fast_temp_root(
        getattr(settings, "job_temp_root", Path("/var/lib/mediasaveo/jobs"))
        if settings is not None
        else Path("/var/lib/mediasaveo/jobs"),
        use_tmpfs=bool(getattr(settings, "enable_tmpfs_workspace", True))
        if settings is not None
        else True,
    )
    inline_job_id = f"inline_{chosen.result_id[:16]}"
    try:
        async with JobWorkspace(temp_root, inline_job_id) as workspace:
            discovery = await registry.discover_with_fallback(norm.normalized_url)
            if discovery.count_kind == DiscoveryCountKind.ZERO or not discovery.items:
                raise MediaSaveoError(ErrorCode.NO_MEDIA_FOUND, "No downloadable media found.")
            item = discovery.items[0]
            fmt = select_group_auto_format(item.formats, prefer_audio=False, target_height=720)
            if fmt is None and item.formats:
                fmt = item.formats[0]
            if fmt is None:
                raise MediaSaveoError(ErrorCode.NO_MEDIA_FOUND, "No supported formats available.")

            adapter = registry.resolve(norm.normalized_url)
            downloaded_path = await adapter.download(
                ProcessingRequest(
                    job_id=inline_job_id,
                    user_id=chosen.from_user.id,
                    chat_id=chosen.from_user.id,
                    provider_id=discovery.provider_id,
                    normalized_url=norm.normalized_url,
                    item_index=item.item_index,
                    source_url=item.source_url,
                    format_signature=fmt.format_signature,
                    selected_format=fmt,
                    workspace_dir=str(workspace.path),
                ),
                workspace_dir=workspace.path,
            )
            bot_api_cap = (
                getattr(settings, "bot_api_max_bytes", 51_380_224) if settings else 51_380_224
            )
            if downloaded_path.stat().st_size > bot_api_cap:
                raise MediaSaveoError(
                    ErrorCode.FILE_TOO_LARGE,
                    "Inline delivery is limited to 50 MB; send the link in bot DM for up to 2 GB.",
                )

            caption = build_delivery_caption(item.title, source_cls)
            staging_chat = (
                getattr(settings, "mtproto_dump_chat_id", None) if settings else None
            ) or chosen.from_user.id
            file_id, file_unique_id, media_kind = await _upload_temp_for_file_id(
                bot=bot,
                staging_chat_id=int(staging_chat),
                file_path=downloaded_path,
                output_kind=fmt.output_kind,
                caption=caption,
            )
            if not file_id:
                raise MediaSaveoError(ErrorCode.PROCESSING_FAILED, "Could not upload inline media.")

            if media_cache is not None and source_cls.source_name != "TeraBox":
                with contextlib.suppress(Exception):
                    await media_cache.put(
                        url_hash=norm.url_hash,
                        format_signature=fmt.format_signature,
                        entry=CachedMediaEntry(
                            telegram_file_id=file_id,
                            telegram_file_unique_id=file_unique_id,
                            media_type=media_kind,
                            file_size_bytes=downloaded_path.stat().st_size,
                            duration_seconds=item.duration_seconds,
                        ),
                    )

            await bot.edit_message_media(
                inline_message_id=inline_msg_id,
                media=_build_input_media(media_type=media_kind, file_id=file_id, caption=caption),
                reply_markup=None,
            )
            dl_log_ch = getattr(settings, "download_log_channel_id", None) if settings else None
            if dl_log_ch:
                await send_download_log(
                    bot=bot,
                    channel_id=dl_log_ch,
                    title=item.title,
                    url=norm.normalized_url,
                    user_id=chosen.from_user.id,
                    username=getattr(chosen.from_user, "username", None),
                    display_name=getattr(chosen.from_user, "first_name", None),
                    source_name=source_cls.source_name,
                    surface="Inline Chat",
                )
    except MediaSaveoError as exc:
        with contextlib.suppress(TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter):
            await bot.edit_message_text(
                inline_message_id=inline_msg_id,
                text=build_error_card(exc.user_message),
                reply_markup=None,
            )
    except Exception:
        with contextlib.suppress(TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter):
            await bot.edit_message_text(
                inline_message_id=inline_msg_id,
                text=build_error_card(get_user_safe_message(ErrorCode.PROCESSING_FAILED)),
                reply_markup=None,
            )


@router.chosen_inline_result()
async def handle_chosen_inline_result(
    chosen: ChosenInlineResult,
    redis_client: Redis | None = None,
    job_service: BotJobService | None = None,
    media_cache: TwoTierMediaCache | None = None,
    user_repo: UserRepository | None = None,
    force_join_service: ForceJoinService | None = None,
    admin_user_ids: list[int] | None = None,
    settings: Settings | None = None,
) -> None:
    """Trigger background same-chat extraction when an inline article result is chosen."""
    logger.info(
        "chosen_inline_result",
        result_id=chosen.result_id,
        user_id=chosen.from_user.id,
    )
    target = await _pop_chosen_target(chosen.result_id, redis_client)
    if target is None or not getattr(chosen, "inline_message_id", None):
        return
    url, _ = target
    task = asyncio.create_task(
        _process_chosen_inline_extraction(
            chosen=chosen,
            url=url,
            job_service=job_service,
            media_cache=media_cache,
            user_repo=user_repo,
            force_join_service=force_join_service,
            admin_user_ids=admin_user_ids,
            settings=settings,
        )
    )
    _BG_INLINE_TASKS.add(task)
    task.add_done_callback(_BG_INLINE_TASKS.discard)
