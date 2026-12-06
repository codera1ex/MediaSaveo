"""Unit tests for lossless remux, ready-MP4 passthrough, yt-dlp fragments, and Local Bot API."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.services.bot_factory import build_bot_from_settings
from core.config import Settings
from core.contracts.media import MediaFormat, OutputKind, ProcessingRequest
from core.processing.ffmpeg_processor import (
    FFmpegProcessor,
    MediaProbeResult,
    is_telegram_native_mp4,
)
from core.processing.workspace import JobWorkspace
from core.providers.ytdlp_adapter import YtDlpAdapter


def test_is_telegram_native_mp4_supports_lossless_hevc_and_av1() -> None:
    assert is_telegram_native_mp4(
        MediaProbeResult(
            duration_seconds=30,
            width=1920,
            height=1080,
            video_codec="hevc",
            audio_codec="aac",
            format_name="matroska,webm",
        )
    )
    assert is_telegram_native_mp4(
        MediaProbeResult(
            duration_seconds=30,
            width=1920,
            height=1080,
            video_codec="av1",
            audio_codec="aac",
            format_name="mp4,mov",
        )
    )


def test_ffmpeg_build_command_uses_stream_copy_for_hevc_and_av1(tmp_path: Path) -> None:
    proc = FFmpegProcessor()
    probe = MediaProbeResult(
        duration_seconds=20,
        width=1280,
        height=720,
        video_codec="hevc",
        audio_codec="aac",
        format_name="matroska",
    )
    cmd, fast = proc.build_ffmpeg_command(
        input_path=tmp_path / "in.mkv",
        output_path=tmp_path / "out.mp4",
        output_kind=OutputKind.VIDEO_MP4,
        probe=probe,
        title="Sample",
    )
    assert fast is False or "-c" in cmd
    assert fast is True
    assert "-c" in cmd and "copy" in cmd
    assert "-movflags" in cmd and "+faststart" in cmd


@pytest.mark.asyncio
async def test_ffmpeg_process_skips_remux_for_already_ready_mp4(tmp_path: Path) -> None:
    ready_mp4 = tmp_path / "ready.mp4"
    ready_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom\x00\x00\x00\x08moov")

    probe_json = json.dumps(
        {
            "format": {"duration": "15.0", "format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720},
                {"codec_type": "audio", "codec_name": "aac"},
            ],
        }
    ).encode("utf-8")

    runner = AsyncMock(return_value=(0, probe_json, b""))
    proc = FFmpegProcessor(runner=runner)

    req = ProcessingRequest(
        job_id="j_fast",
        user_id=1,
        chat_id=1,
        provider_id="ytdlp",
        normalized_url="https://example.com/v",
        item_index=0,
        source_url="https://example.com/v",
        format_signature="mp4_720p",
        selected_format=MediaFormat(
            format_id="22",
            format_signature="mp4_720p",
            label="720p MP4",
            ext="mp4",
            output_kind=OutputKind.VIDEO_MP4,
        ),
        output_kind=OutputKind.VIDEO_MP4,
        title="Ready Clip",
        workspace_dir=str(tmp_path),
    )

    async with JobWorkspace(tmp_path, "ws_fast") as ws:
        out = await proc.process(req, ready_mp4, ws)

    # Only ffprobe ran; ffmpeg remux subprocess was completely skipped!
    assert runner.await_count == 1
    assert out.file_path == ready_mp4
    assert out.was_fast_remuxed is True
    assert out.width == 1280
    assert out.height == 720


def test_ytdlp_concurrent_fragments_and_chunk_size() -> None:
    adapter = YtDlpAdapter()
    opts = adapter._base_ydl_opts()
    assert opts["concurrent_fragment_downloads"] == 8
    assert opts["http_chunk_size"] == 10 * 1024 * 1024


@pytest.mark.asyncio
async def test_build_bot_from_settings_supports_local_bot_api() -> None:
    local_settings = Settings(
        bot_token="123456:TESTTOKEN",
        telegram_api_base_url="http://127.0.0.1:8081",
    )
    local_bot = build_bot_from_settings(local_settings)
    try:
        assert local_bot.session.api.base.startswith("http://127.0.0.1:8081")
        assert local_bot.session.api.is_local is True
    finally:
        await local_bot.session.close()

    cloud_settings = Settings(bot_token="123456:TESTTOKEN", telegram_api_base_url=None)
    cloud_bot = build_bot_from_settings(cloud_settings)
    try:
        assert cloud_bot.session.api.is_local is False
    finally:
        await cloud_bot.session.close()
