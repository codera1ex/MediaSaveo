"""Unit tests for /start aud_<11-char-youtube-video-id> direct audio deep links."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.handlers.start_help import handle_start
from bot.middlewares.force_join import ForceJoinMiddleware
from core.contracts.media import (
    DiscoveryCountKind,
    DiscoveryResult,
    MediaFormat,
    MediaItem,
    OutputKind,
)
from core.security.url_normalizer import normalize_url


def _make_dm_message(text: str, user_id: int = 1001) -> MagicMock:
    msg = MagicMock()
    msg.text = text
    msg.date = datetime.now(UTC)
    msg.chat = SimpleNamespace(id=user_id, type="private", title=None)
    msg.from_user = SimpleNamespace(
        id=user_id,
        first_name="Alice",
        username="alice",
    )
    msg.bot = MagicMock()
    msg.bot.id = 999
    msg.bot.send_chat_action = AsyncMock()
    msg.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="MediaSaveoBot"))
    status_msg = MagicMock()
    status_msg.message_id = 77
    status_msg.edit_text = AsyncMock()
    msg.answer = AsyncMock(return_value=status_msg)
    return msg


@pytest.mark.asyncio
@pytest.mark.parametrize("video_id", ["dQw4w9WgXcQ", "a_B-12345xy"])
async def test_start_aud_deeplink_dispatches_direct_audio_and_skips_welcome(
    video_id: str,
) -> None:
    msg = _make_dm_message(f"/start aud_{video_id}")
    user_repo = MagicMock()
    user_repo.upsert_user_track_new = AsyncMock(return_value=(MagicMock(), False))

    job_service = MagicMock()
    job_service.supports_direct_download = True
    job_service.enqueue_direct_download = AsyncMock(return_value="job-123")
    job_service.start_discovery = AsyncMock()

    callback_store = MagicMock()

    await handle_start(
        msg,
        user_repo=user_repo,
        job_service=job_service,
        callback_store=callback_store,
    )

    user_repo.upsert_user_track_new.assert_awaited_once_with(1001, username="alice")
    msg.answer.assert_awaited_once()
    assert "Please wait" in msg.answer.call_args.args[0]
    job_service.enqueue_direct_download.assert_awaited_once_with(
        user_id=1001,
        chat_id=1001,
        status_message_id=77,
        url=f"https://www.youtube.com/watch?v={video_id}",
        prefer_audio=True,
    )
    job_service.start_discovery.assert_not_called()


@pytest.mark.asyncio
async def test_start_aud_deeplink_discovery_mode_bypasses_format_picker() -> None:
    video_id = "dQw4w9WgXcQ"
    yt_url = f"https://www.youtube.com/watch?v={video_id}"
    norm = normalize_url(yt_url)

    msg = _make_dm_message(f"/start aud_{video_id}")
    user_repo = MagicMock()
    user_repo.upsert_user = AsyncMock()

    audio_fmt = MediaFormat(
        format_id="bestaudio/best",
        format_signature="mp3_audio",
        label="MP3 Audio",
        ext="mp3",
        output_kind=OutputKind.AUDIO_MP3,
        is_audio_only=True,
    )
    video_fmt = MediaFormat(
        format_id="bestvideo+bestaudio",
        format_signature="mp4_720p",
        label="720p MP4",
        ext="mp4",
        output_kind=OutputKind.VIDEO_MP4,
        height=720,
    )
    discovery = DiscoveryResult(
        provider_id="ytdlp",
        normalized_url=norm.normalized_url,
        url_hash=norm.url_hash,
        count_kind=DiscoveryCountKind.SINGLE,
        items=[
            MediaItem(
                item_index=0,
                title="Test Track",
                source_url=yt_url,
                formats=[video_fmt, audio_fmt],
            )
        ],
        total_available_count=1,
    )

    job_service = MagicMock()
    job_service.supports_direct_download = False
    job_service.supersede_user_jobs = AsyncMock()
    job_service.start_discovery = AsyncMock(return_value=("job-456", discovery))
    job_service.enqueue_processing = AsyncMock()

    await handle_start(
        msg,
        user_repo=user_repo,
        job_service=job_service,
        callback_store=MagicMock(),
    )

    job_service.start_discovery.assert_awaited_once_with(
        user_id=1001,
        chat_id=1001,
        url=yt_url,
        prefer_audio=True,
    )
    job_service.enqueue_processing.assert_awaited_once_with(
        user_id=1001,
        chat_id=1001,
        status_message_id=77,
        job_id="job-456",
        item_index=0,
        format_signature="mp3_audio",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload_text",
    [
        "/start",
        "/start aud_short",
        "/start aud_toolong12345",
        "/start aud_bad!char123",
    ],
)
async def test_start_invalid_or_plain_payload_preserves_welcome_flow(
    payload_text: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    msg = _make_dm_message(payload_text)
    user_repo = MagicMock()
    user_repo.upsert_user = AsyncMock()
    user_repo.attribute_referral = AsyncMock(return_value=(False, "invalid"))

    job_service = MagicMock()
    job_service.supports_direct_download = True
    job_service.enqueue_direct_download = AsyncMock()

    send_welcome = AsyncMock()
    monkeypatch.setattr("bot.handlers.start_help._send_welcome_card", send_welcome)
    monkeypatch.setattr("bot.handlers.start_help._delete_previous_dm_start_message", AsyncMock())

    await handle_start(
        msg,
        user_repo=user_repo,
        job_service=job_service,
        callback_store=MagicMock(),
    )

    job_service.enqueue_direct_download.assert_not_called()
    send_welcome.assert_awaited_once()


@pytest.mark.asyncio
async def test_force_join_blocks_non_member_on_aud_deeplink_without_referral() -> None:
    from aiogram.types import Message

    event = MagicMock(spec=Message)
    event.text = "/start aud_dQw4w9WgXcQ"
    event.chat = SimpleNamespace(id=1001, type="private")
    event.from_user = SimpleNamespace(id=1001, username="alice")
    event.answer = AsyncMock()

    force_join = MagicMock()
    force_join.is_enabled = True
    force_join.channel_url = "https://t.me/MediaSaveo"
    force_join.check_membership = AsyncMock(return_value=False)

    user_repo = MagicMock()
    user_repo.attribute_referral = AsyncMock()
    handler = AsyncMock()

    middleware = ForceJoinMiddleware()
    await middleware(
        handler,
        event,
        {
            "force_join_service": force_join,
            "user_repo": user_repo,
            "bot": MagicMock(),
            "admin_user_ids": [],
        },
    )

    handler.assert_not_called()
    user_repo.attribute_referral.assert_not_called()
    event.answer.assert_awaited_once()
