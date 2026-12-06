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


@pytest.mark.asyncio
async def test_range_downloader_parallel_chunks_and_200_fallback(tmp_path: Path) -> None:
    import httpx

    from core.providers.range_downloader import download_ranges_to_file

    payload = b"ABCD" * (5 * 1024 * 1024)  # 20 MB (> 16 MB threshold)
    range_calls: list[str] = []

    def _handler_206(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("Range", "")
        range_calls.append(rng)
        start_s, end_s = rng.replace("bytes=", "").split("-")
        start, end = int(start_s), int(end_s)
        return httpx.Response(
            206,
            content=payload[start : end + 1],
            headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
        )

    dest = tmp_path / "ranged.bin"
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_206)) as client:
        ok = await download_ranges_to_file(
            client,
            "https://cdn.example.com/big.mp4",
            dest,
            total_bytes=len(payload),
            headers={},
            concurrency=4,
        )
    assert ok is True
    assert len(range_calls) == 5  # 20 MB / 4 MB chunks = 5 parallel range calls
    assert dest.read_bytes() == payload

    # Fallback when server returns 200 instead of 206
    def _handler_200(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"full")

    dest_fb = tmp_path / "fallback.bin"
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_200)) as client:
        ok_fb = await download_ranges_to_file(
            client,
            "https://cdn.example.com/big.mp4",
            dest_fb,
            total_bytes=len(payload),
            headers={},
        )
    assert ok_fb is False
    assert not dest_fb.exists()


@pytest.mark.asyncio
async def test_mtproto_parallel_upload_uses_save_big_file_part_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from telethon.tl.types import InputFileBig  # type: ignore[import-untyped]

    from core.delivery.mtproto_client import BotTokenMTProtoUploader

    big_file = tmp_path / "big_video.mp4"
    big_file.write_bytes(b"\x01" * (11 * 1024 * 1024))  # 11 MB (> 10 MB parallel threshold)

    class _FakeTelethonClient:
        def __init__(self) -> None:
            self.parts: list[int] = []

        async def __call__(self, req: object) -> bool:
            self.parts.append(int(getattr(req, "file_part", -1)))
            return True

    monkeypatch.setattr("core.delivery.mtproto_client.TelegramClient", _FakeTelethonClient)

    uploader = BotTokenMTProtoUploader(
        api_id=111111,
        api_hash="a" * 32,
        bot_token="123456:TOKEN",
        upload_concurrency=6,
    )
    fake_client = _FakeTelethonClient()
    uploader._client = fake_client  # type: ignore[assignment]

    progress_events: list[tuple[int, int]] = []

    async def _on_prog(sent: int, total: int) -> None:
        progress_events.append((sent, total))

    handle = await uploader._upload_file_parallel(
        big_file,
        file_size=big_file.stat().st_size,
        progress_cb=_on_prog,
    )
    assert isinstance(handle, InputFileBig)
    assert handle.parts == 22  # 11 MB / 512 KB = 22 parts
    assert sorted(fake_client.parts) == list(range(22))
    assert len(progress_events) == 22


def test_format_wait_text_preserves_clean_style_with_optional_progress() -> None:
    from bot.ui.progress import PLEASE_WAIT_TEXT, format_wait_text

    assert format_wait_text() == PLEASE_WAIT_TEXT
    assert format_wait_text(stage="Downloading", percent=45.0) == PLEASE_WAIT_TEXT
    assert format_wait_text(stage="Uploading", percent=80.0) == PLEASE_WAIT_TEXT


@pytest.mark.asyncio
async def test_progress_listener_keeps_please_wait_untouched_during_active_progress() -> None:
    import asyncio
    from contextlib import suppress
    from unittest.mock import MagicMock

    from bot.main import _progress_listener
    from core.queue.job_queue import ProgressEvent

    events = [
        ProgressEvent(
            job_id="j1",
            chat_id=10,
            message_id=20,
            stage="Downloading",
            percent=25.0,
            completed=False,
        ),
        ProgressEvent(
            job_id="j1",
            chat_id=10,
            message_id=20,
            stage="Uploading",
            percent=75.0,
            completed=False,
        ),
        ProgressEvent(
            job_id="j1",
            chat_id=10,
            message_id=20,
            stage="Completed",
            percent=100.0,
            completed=True,
        ),
    ]

    class _FakePubSub:
        async def subscribe(self, _channel: str) -> None:
            return None

        async def listen(self):  # type: ignore[no-untyped-def]
            for ev in events:
                yield {"type": "message", "data": ev.model_dump_json()}
            raise asyncio.CancelledError

        async def unsubscribe(self, _channel: str) -> None:
            return None

        async def aclose(self) -> None:
            return None

    redis_client = MagicMock()
    redis_client.pubsub.return_value = _FakePubSub()
    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    bot.delete_message = AsyncMock()

    with suppress(asyncio.CancelledError):
        await _progress_listener(bot=bot, redis_client=redis_client, min_interval_seconds=3.0)

    bot.edit_message_text.assert_not_awaited()
    bot.delete_message.assert_awaited_once_with(chat_id=10, message_id=20)


@pytest.mark.asyncio
async def test_ytdlp_youtube_bot_check_retries_multi_client_profiles_with_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yt_dlp  # type: ignore[import-untyped]

    from core.errors.taxonomy import ErrorCode, MediaSaveoError

    monkeypatch.setattr("core.providers.ytdlp_adapter.validate_url", AsyncMock())

    tried_clients: list[list[str] | None] = []
    seen_proxies: list[str | None] = []

    def _fake_extract(self: YtDlpAdapter, url: str, opts: dict[str, object]) -> dict[str, object]:
        _ = url
        ext_args = opts.get("extractor_args")
        yt_args = ext_args.get("youtube") if isinstance(ext_args, dict) else None
        clients = yt_args.get("player_client") if isinstance(yt_args, dict) else None
        tried_clients.append(clients)
        seen_proxies.append(opts.get("proxy") if isinstance(opts.get("proxy"), str) else None)
        if clients != ["mweb", "web_safari"]:
            raise yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")
        return {
            "title": "Sample YT",
            "duration": 42,
            "formats": [
                {
                    "format_id": "18",
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "acodec": "mp4a.40.2",
                    "height": 360,
                    "url": "https://rr1---sn.googlevideo.com/videoplayback",
                }
            ],
        }

    monkeypatch.setattr(YtDlpAdapter, "_extract_info_sync", _fake_extract)

    adapter = YtDlpAdapter(operator_youtube_proxy_url="socks5://127.0.0.1:40000")
    res = await adapter.discover("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert res.items[0].title == "Sample YT"
    assert tried_clients == [None, ["android_vr", "tv"], ["mweb", "web_safari"]]
    assert all(p == "socks5://127.0.0.1:40000" for p in seen_proxies)

    # When all profiles fail with bot verification, raises ACCESS_RESTRICTED
    def _always_bot_check(
        self: YtDlpAdapter,
        url: str,
        opts: dict[str, object],
    ) -> dict[str, object]:
        _ = (self, url, opts)
        raise yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")

    monkeypatch.setattr(YtDlpAdapter, "_extract_info_sync", _always_bot_check)
    with pytest.raises(MediaSaveoError) as exc_info:
        await adapter.discover("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert exc_info.value.code == ErrorCode.ACCESS_RESTRICTED
