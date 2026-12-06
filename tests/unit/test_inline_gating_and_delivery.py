"""Unit tests for strict /start + channel-join inline gate and same-chat inline delivery."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import InlineQuery, InlineQueryResultArticle

from bot.handlers.inline import (
    _pop_chosen_target,
    _process_chosen_inline_extraction,
    handle_inline_query,
)
from bot.middlewares.force_join import ForceJoinMiddleware
from bot.services.force_join import ForceJoinService
from bot.ui.progress import PLEASE_WAIT_TEXT
from core.contracts.media import (
    DiscoveryCountKind,
    DiscoveryResult,
    MediaFormat,
    MediaItem,
    OutputKind,
)
from core.errors.taxonomy import ErrorCode, MediaSaveoError
from core.providers.compatibility_registry import CompatibilityRegistry
from core.providers.registry import ProviderRegistry


@pytest.mark.asyncio
async def test_inline_blocks_unstarted_user_in_handler_and_group_middleware() -> None:
    bot = MagicMock()
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))

    user_repo = MagicMock()
    user_repo.get_user = AsyncMock(return_value=None)

    fj = ForceJoinService(channel_id="-100123", channel_url="https://t.me/testch")

    # 1. Direct handler blocks unstarted user
    iq = MagicMock(spec=InlineQuery)
    iq.from_user = SimpleNamespace(id=101)
    iq.query = "https://youtube.com/watch?v=abc"
    iq.bot = bot
    iq.answer = AsyncMock()

    await handle_inline_query(
        iq,
        user_repo=user_repo,
        force_join_service=fj,
        admin_user_ids=[],
    )
    assert iq.answer.call_args.kwargs["results"] == []
    btn = iq.answer.call_args.kwargs["button"]
    assert btn.start_parameter == "join"
    assert "Start Bot" in btn.text

    # 2. Middleware blocks unstarted user even when InlineQuery originates from a supergroup
    mw = ForceJoinMiddleware()
    handler = AsyncMock()
    iq_group = MagicMock(spec=InlineQuery)
    iq_group.from_user = SimpleNamespace(id=101)
    iq_group.chat_type = "supergroup"
    iq_group.answer = AsyncMock()

    res = await mw(
        handler,
        iq_group,
        {
            "force_join_service": fj,
            "bot": bot,
            "admin_user_ids": [],
            "user_repo": user_repo,
        },
    )
    assert res is None
    handler.assert_not_awaited()
    assert iq_group.answer.call_args.kwargs["button"].start_parameter == "join"


@pytest.mark.asyncio
async def test_inline_blocks_started_user_who_left_channel() -> None:
    bot = MagicMock()
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="left"))

    user_repo = MagicMock()
    user_repo.get_user = AsyncMock(return_value=SimpleNamespace(telegram_user_id=202))

    fj = ForceJoinService(channel_id="-100123", channel_url="https://t.me/testch")

    iq = MagicMock(spec=InlineQuery)
    iq.from_user = SimpleNamespace(id=202)
    iq.query = "https://youtube.com/watch?v=abc"
    iq.bot = bot
    iq.answer = AsyncMock()

    await handle_inline_query(
        iq,
        user_repo=user_repo,
        force_join_service=fj,
        admin_user_ids=[],
    )
    assert iq.answer.call_args.kwargs["results"] == []
    assert iq.answer.call_args.kwargs["button"].start_parameter == "join"
    assert "Join Channel" in iq.answer.call_args.kwargs["button"].text


@pytest.mark.asyncio
async def test_verified_user_inline_extracts_and_delivers_or_shows_halocaine_on_error(
    tmp_path: Path,
) -> None:
    bot = MagicMock()
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="mediasaveo_test_bot"))
    bot.send_video = AsyncMock(
        return_value=SimpleNamespace(
            message_id=99,
            video=SimpleNamespace(file_id="vid_fid_99", file_unique_id="vid_uniq_99"),
        )
    )
    bot.delete_message = AsyncMock()
    bot.edit_message_media = AsyncMock()
    bot.edit_message_text = AsyncMock()

    user_repo = MagicMock()
    user_repo.get_user = AsyncMock(return_value=SimpleNamespace(telegram_user_id=303))
    fj = ForceJoinService(channel_id="-100123", channel_url="https://t.me/testch")
    compat = CompatibilityRegistry.load_from_manifests()

    iq = MagicMock(spec=InlineQuery)
    iq.from_user = SimpleNamespace(id=303)
    iq.query = "https://youtube.com/watch?v=abc123"
    iq.bot = bot
    iq.answer = AsyncMock()

    await handle_inline_query(
        iq,
        compat_registry=compat,
        user_repo=user_repo,
        force_join_service=fj,
        admin_user_ids=[],
    )
    results = iq.answer.call_args.kwargs["results"]
    assert len(results) == 1
    assert isinstance(results[0], InlineQueryResultArticle)
    assert results[0].input_message_content.message_text == PLEASE_WAIT_TEXT

    target = await _pop_chosen_target(results[0].id)
    assert target is not None
    extracted_url, _ = target

    # Simulate provider extraction & same-chat edit_message_media delivery
    media_file = tmp_path / "sample.mp4"
    media_file.write_bytes(b"mp4bytes")

    fmt = MediaFormat(
        format_id="22",
        format_signature="mp4_720p",
        label="720p MP4",
        ext="mp4",
        output_kind=OutputKind.VIDEO_MP4,
    )
    discovery = DiscoveryResult(
        provider_id="ytdlp",
        normalized_url=extracted_url,
        url_hash="c" * 64,
        count_kind=DiscoveryCountKind.SINGLE,
        items=[
            MediaItem(
                item_index=0,
                title="Test Video",
                source_url=extracted_url,
                duration_seconds=20,
                formats=[fmt],
            )
        ],
        total_available_count=1,
    )
    adapter = MagicMock()
    adapter.can_handle = MagicMock(return_value=True)
    adapter.discover = AsyncMock(return_value=discovery)
    adapter.download = AsyncMock(return_value=media_file)

    registry = ProviderRegistry([adapter])
    job_service = SimpleNamespace(_registry=registry)
    settings = SimpleNamespace(
        job_temp_root=tmp_path,
        enable_tmpfs_workspace=False,
        bot_api_max_bytes=51_380_224,
        mtproto_dump_chat_id=None,
    )
    chosen = SimpleNamespace(
        result_id=results[0].id,
        from_user=SimpleNamespace(id=303),
        inline_message_id="inline_msg_1",
        bot=bot,
    )

    await _process_chosen_inline_extraction(
        chosen=chosen,  # type: ignore[arg-type]
        url=extracted_url,
        job_service=job_service,  # type: ignore[arg-type]
        media_cache=None,
        user_repo=user_repo,
        force_join_service=fj,
        admin_user_ids=[],
        settings=settings,  # type: ignore[arg-type]
    )
    bot.edit_message_media.assert_awaited_once()
    assert bot.edit_message_media.call_args.kwargs["inline_message_id"] == "inline_msg_1"
    assert bot.edit_message_media.call_args.kwargs["media"].media == "vid_fid_99"

    # Failure path includes @halocaine in inline_message_id edit
    adapter.discover = AsyncMock(
        side_effect=MediaSaveoError(ErrorCode.SOURCE_UNAVAILABLE, "upstream fail")
    )
    await _process_chosen_inline_extraction(
        chosen=chosen,  # type: ignore[arg-type]
        url=extracted_url,
        job_service=job_service,  # type: ignore[arg-type]
        media_cache=None,
        user_repo=user_repo,
        force_join_service=fj,
        admin_user_ids=[],
        settings=settings,  # type: ignore[arg-type]
    )
    bot.edit_message_text.assert_awaited_once()
    assert "@halocaine" in bot.edit_message_text.call_args.kwargs["text"]
