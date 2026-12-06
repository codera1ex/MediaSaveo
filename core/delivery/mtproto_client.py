"""Bot-Token MTProto uploader (Telethon) for 50 MB - 2 GB direct Telegram delivery (ADR-001)."""

import asyncio
import contextlib
import math
import re
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from telethon import TelegramClient  # type: ignore[import-untyped]
from telethon.errors import (  # type: ignore[import-untyped]
    AccessTokenExpiredError,
    AccessTokenInvalidError,
    ApiIdInvalidError,
    ApiIdPublishedFloodError,
    AuthKeyError,
    FloodWaitError,
    RPCError,
)
from telethon.tl.functions.upload import (  # type: ignore[import-untyped]
    SaveBigFilePartRequest,
)
from telethon.tl.types import (  # type: ignore[import-untyped]
    DocumentAttributeAudio,
    DocumentAttributeVideo,
    InputFileBig,
)

from core.contracts.media import OutputKind, ProcessedOutput
from core.errors.taxonomy import ErrorCode, MediaSaveoError
from core.logging import get_logger

logger = get_logger("core.delivery.mtproto")

MTProtoProgressCallback = Callable[[int, int], Awaitable[None]]

_PLACEHOLDER_API_IDS = frozenset({12345678})
_PLACEHOLDER_API_HASHES = frozenset({"0123456789abcdef0123456789abcdef"})
_API_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")

_AUTH_RPC_ERRORS = (
    ApiIdInvalidError,
    ApiIdPublishedFloodError,
    AccessTokenInvalidError,
    AccessTokenExpiredError,
    AuthKeyError,
)


def validate_mtproto_credentials(
    *,
    api_id: int | None,
    api_hash: str | None,
    bot_token: str | None,
) -> str | None:
    """Return None when Bot-Token MTProto credentials look valid, else a safe reason."""
    if not api_id or not api_hash or not bot_token:
        return "missing TELEGRAM_API_ID, TELEGRAM_API_HASH, or BOT_TOKEN"
    if api_id <= 0 or api_id in _PLACEHOLDER_API_IDS:
        return "TELEGRAM_API_ID is placeholder or non-positive"
    cleaned_hash = api_hash.strip()
    if cleaned_hash.lower() in _PLACEHOLDER_API_HASHES:
        return "TELEGRAM_API_HASH matches the .env.example placeholder"
    if not _API_HASH_RE.fullmatch(cleaned_hash):
        return "TELEGRAM_API_HASH must be a 32-character hexadecimal string"
    if ":" not in bot_token.strip():
        return "BOT_TOKEN format is invalid"
    return None


_PARALLEL_MTPROTO_MIN_BYTES = 10 * 1024 * 1024  # 10 MB
_MTPROTO_PART_BYTES = 512 * 1024  # 512 KB max Telethon part size


class BotTokenMTProtoUploader:
    """Uploads files 50 MB - 2 GB strictly using Bot-Token MTProto auth (no userbot)."""

    def __init__(
        self,
        *,
        api_id: int,
        api_hash: str,
        bot_token: str,
        session_name: str = "mediasaveo_mtproto",
        upload_concurrency: int = 6,
    ) -> None:
        self._api_id = api_id
        self._api_hash = api_hash.strip()
        self._bot_token = bot_token.strip()
        self._session_name = session_name
        self._upload_concurrency = max(1, min(12, upload_concurrency))
        self._client: TelegramClient | None = None
        self._last_message_ids: list[int] = []
        self._task_message_ids: dict[int, list[int]] = {}

    @staticmethod
    def _current_task_key() -> int | None:
        task = asyncio.current_task()
        return id(task) if task is not None else None

    def _reset_message_ids(self) -> None:
        key = self._current_task_key()
        if key is not None:
            self._task_message_ids[key] = []
        else:
            self._last_message_ids.clear()

    def pop_last_message_ids(self) -> tuple[int, ...]:
        """Return and clear Telegram message IDs created by the current task's upload."""
        key = self._current_task_key()
        if key is not None and key in self._task_message_ids:
            return tuple(self._task_message_ids.pop(key))
        ids = tuple(self._last_message_ids)
        self._last_message_ids.clear()
        return ids

    def _record_message_id(self, msg_id: int) -> None:
        key = self._current_task_key()
        if key is not None:
            self._task_message_ids.setdefault(key, []).append(msg_id)
        else:
            self._last_message_ids.append(msg_id)

    async def start(self) -> None:
        """Initialize and authenticate Telethon strictly with bot_token."""
        if self._client is not None:
            return
        cred_issue = validate_mtproto_credentials(
            api_id=self._api_id,
            api_hash=self._api_hash,
            bot_token=self._bot_token,
        )
        if cred_issue is not None:
            logger.error("mtproto_credentials_invalid", reason=cred_issue)
            raise MediaSaveoError(
                ErrorCode.PROCESSING_FAILED,
                f"Invalid MTProto credentials: {cred_issue}",
                user_message=(
                    "Large-file upload (>50 MB) is unavailable due to invalid Telegram API "
                    "credentials on the server."
                ),
            )

        client = TelegramClient(self._session_name, self._api_id, self._api_hash)
        try:
            await client.start(bot_token=self._bot_token)
        except _AUTH_RPC_ERRORS as exc:
            logger.error(
                "mtproto_auth_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            with contextlib.suppress(Exception):
                await client.disconnect()
            raise MediaSaveoError(
                ErrorCode.PROCESSING_FAILED,
                f"MTProto Bot authentication failed ({type(exc).__name__}): {exc}",
                user_message=(
                    "Large-file upload (>50 MB) failed due to invalid Telegram API credentials."
                ),
            ) from exc
        except (RPCError, OSError, TimeoutError, ValueError) as exc:
            logger.warning(
                "mtproto_connect_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            with contextlib.suppress(Exception):
                await client.disconnect()
            raise MediaSaveoError(
                ErrorCode.SOURCE_UNAVAILABLE,
                f"MTProto connection failed ({type(exc).__name__}): {exc}",
                user_message="Large-file upload connection failed. Please try a smaller format.",
            ) from exc
        self._client = client

    async def close(self) -> None:
        """Disconnect the MTProto client."""
        if self._client is not None:
            await self._client.disconnect()
            self._client = None

    async def _upload_file_parallel(
        self,
        file_path: Path,
        *,
        file_size: int,
        progress_cb: MTProtoProgressCallback | None = None,
    ) -> InputFileBig | None:
        """Upload 512 KB parts concurrently using SaveBigFilePartRequest."""
        if (
            self._client is None
            or self._upload_concurrency <= 1
            or file_size < _PARALLEL_MTPROTO_MIN_BYTES
            or not isinstance(self._client, TelegramClient)
        ):
            return None

        total_parts = math.ceil(file_size / _MTPROTO_PART_BYTES)
        if total_parts <= 1:
            return None

        file_id = secrets.randbits(63)
        sem = asyncio.Semaphore(self._upload_concurrency)
        read_lock = asyncio.Lock()
        sent_bytes = 0
        client = self._client

        def _read_part(part_idx: int) -> bytes:
            with file_path.open("rb") as fh:
                fh.seek(part_idx * _MTPROTO_PART_BYTES)
                return fh.read(_MTPROTO_PART_BYTES)

        async def _send_part(part_idx: int) -> None:
            nonlocal sent_bytes
            async with sem:
                async with read_lock:
                    data = _read_part(part_idx)
                await client(
                    SaveBigFilePartRequest(
                        file_id=file_id,
                        file_part=part_idx,
                        file_total_parts=total_parts,
                        bytes=data,
                    )
                )
                sent_bytes += len(data)
                if progress_cb is not None:
                    await progress_cb(min(sent_bytes, file_size), file_size)

        await asyncio.gather(*(_send_part(idx) for idx in range(total_parts)))
        return InputFileBig(id=file_id, parts=total_parts, name=file_path.name)

    async def upload_media(
        self,
        *,
        chat_id: int,
        output: ProcessedOutput,
        caption: str | None = None,
        progress_cb: MTProtoProgressCallback | None = None,
    ) -> tuple[str | None, str | None]:
        """Upload media up to 2 GB via Bot-Token MTProto and return (file_id, unique_id)."""
        if self._client is None:
            await self.start()
        assert self._client is not None

        if not output.file_path.exists():
            raise MediaSaveoError(ErrorCode.PROCESSING_FAILED, "Output file missing for MTProto.")

        attributes: list[Any] = []
        supports_streaming = False
        if output.output_kind == OutputKind.VIDEO_MP4:
            supports_streaming = True
            if output.width and output.height:
                attributes.append(
                    DocumentAttributeVideo(
                        duration=output.duration_seconds or 0,
                        w=output.width,
                        h=output.height,
                        supports_streaming=True,
                    )
                )
        elif output.output_kind in {
            OutputKind.AUDIO_MP3,
            OutputKind.AUDIO_M4A,
            OutputKind.VOICE_OPUS,
        }:
            attributes.append(
                DocumentAttributeAudio(
                    duration=output.duration_seconds or 0,
                    voice=(output.output_kind == OutputKind.VOICE_OPUS),
                    title=output.file_path.stem,
                )
            )

        async def _progress(sent: int, total: int) -> None:
            if progress_cb is not None:
                await progress_cb(sent, total)

        self._reset_message_ids()
        cb = _progress if progress_cb is not None else None
        raw_thumb = getattr(output, "thumbnail_path", None)
        thumb_arg = (
            str(raw_thumb)
            if isinstance(raw_thumb, Path) and raw_thumb.exists()
            else None
        )
        try:
            file_handle: Any = str(output.file_path)
            parallel_handle = await self._upload_file_parallel(
                output.file_path,
                file_size=output.file_size_bytes,
                progress_cb=progress_cb,
            )
            if parallel_handle is not None:
                file_handle = parallel_handle
            else:
                upload_fn = getattr(self._client, "upload_file", None)
                if callable(upload_fn):
                    uploaded = await upload_fn(
                        str(output.file_path),
                        part_size_kb=512,
                        file_size=output.file_size_bytes,
                        file_name=output.file_path.name,
                        progress_callback=cb,
                    )
                    if uploaded is not None:
                        file_handle = uploaded

            msg = await self._client.send_file(
                entity=chat_id,
                file=file_handle,
                caption=caption or "",
                parse_mode="html",
                file_size=output.file_size_bytes,
                supports_streaming=supports_streaming,
                voice_note=(output.output_kind == OutputKind.VOICE_OPUS),
                attributes=attributes or None,
                thumb=thumb_arg,
                progress_callback=cb if file_handle == str(output.file_path) else None,
            )
        except FloodWaitError as exc:
            wait_s = int(getattr(exc, "seconds", 0) or 0)
            if 0 < wait_s <= 5:
                await asyncio.sleep(wait_s + 0.25)
                try:
                    msg = await self._client.send_file(
                        entity=chat_id,
                        file=str(output.file_path),
                        caption=caption or "",
                        parse_mode="html",
                        file_size=output.file_size_bytes,
                        supports_streaming=supports_streaming,
                        voice_note=(output.output_kind == OutputKind.VOICE_OPUS),
                        attributes=attributes or None,
                    )
                except (RPCError, OSError, TimeoutError) as retry_exc:
                    raise MediaSaveoError(
                        ErrorCode.PROCESSING_FAILED,
                        f"MTProto upload failed after flood wait: {retry_exc}",
                    ) from retry_exc
            else:
                raise MediaSaveoError(
                    ErrorCode.PROCESSING_FAILED,
                    f"MTProto upload rate-limited by Telegram ({wait_s}s).",
                    user_message="Telegram upload rate limit reached. Please retry shortly.",
                ) from exc
        except _AUTH_RPC_ERRORS as exc:
            logger.error(
                "mtproto_upload_auth_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            raise MediaSaveoError(
                ErrorCode.PROCESSING_FAILED,
                f"MTProto Bot authentication failed ({type(exc).__name__}): {exc}",
                user_message=(
                    "Large-file upload (>50 MB) failed due to invalid Telegram API credentials."
                ),
            ) from exc
        except (RPCError, OSError, TimeoutError, ValueError) as exc:
            logger.warning(
                "mtproto_upload_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            raise MediaSaveoError(
                ErrorCode.PROCESSING_FAILED,
                f"MTProto upload failed ({type(exc).__name__}): {exc}",
            ) from exc

        msg_id = getattr(msg, "id", None)
        if isinstance(msg_id, int):
            self._record_message_id(msg_id)

        # Telethon messages do not expose Bot-API string file_id directly;
        # return document id string if available or None so caller handles safely.
        doc = getattr(msg, "document", None)
        doc_id = str(doc.id) if doc is not None else None
        return None, doc_id


def is_mtproto_configured(
    *,
    api_id: int | None,
    api_hash: str | None,
    bot_token: str | None,
) -> bool:
    """Return True when all Bot-Token MTProto credentials are valid and non-placeholder."""
    return (
        validate_mtproto_credentials(
            api_id=api_id,
            api_hash=api_hash,
            bot_token=bot_token,
        )
        is None
    )
