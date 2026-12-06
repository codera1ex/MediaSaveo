"""Unit tests for Media Saveo Control Center telemetry, SOCKS5 probes, and proxy wiring."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery, Message

from bot.handlers.admin import handle_admin_callback, handle_admin_stats
from bot.services.admin_telemetry import (
    clear_telemetry_caches,
    format_uptime,
    probe_proxy,
)
from core.providers.compatibility_registry import CompatibilityRegistry
from core.providers.terabox_provider import TeraboxProvider
from core.providers.ytdlp_adapter import YtDlpAdapter


@pytest.mark.asyncio
async def test_probe_proxy_performs_real_socks5_handshake() -> None:
    async def _handle_socks5(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        greeting = await reader.readexactly(3)
        assert greeting == b"\x05\x01\x00"
        writer.write(b"\x05\x00")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(_handle_socks5, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        res = await probe_proxy(f"socks5://127.0.0.1:{port}", timeout_seconds=1.5)
        assert res.ok is True
        assert res.label == f"socks5://127.0.0.1:{port}"
        assert res.latency_ms is not None
        assert res.latency_ms >= 0

        missing = await probe_proxy(None)
        assert missing.ok is False
        assert missing.label == "not configured"
        assert missing.latency_ms is None
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_control_center_card_renders_telemetry_groups_and_proxies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_telemetry_caches()
    monkeypatch.setattr(
        "bot.services.admin_telemetry.measure_cached_bandwidth_mbps",
        AsyncMock(return_value=412.5),
    )

    async def _handle_socks5(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readexactly(3)
        writer.write(b"\x05\x00")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(_handle_socks5, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    proxy_url = f"socks5://127.0.0.1:{port}"

    try:
        bot = MagicMock()
        bot.get_me = AsyncMock(return_value=SimpleNamespace(username="mediasaveo_bot"))
        redis = MagicMock()
        redis.get = AsyncMock(return_value=None)
        redis.ping = AsyncMock(return_value=True)

        admin_repo = MagicMock()
        admin_repo.get_stats_24h = AsyncMock(
            return_value={
                "total_users": 120,
                "dau_24h": 35,
                "total_groups": 8,
                "active_groups_24h": 3,
                "total_group_downloads": 45,
                "today_group_downloads": 7,
                "total_jobs_24h": 80,
                "completed_jobs_24h": 75,
                "cache_hits_24h": 30,
                "failed_jobs_24h": 2,
                "active_jobs": 1,
                "cached_entries": 200,
            }
        )
        admin_repo.list_recent_errors = AsyncMock(return_value=[])
        admin_repo.record_audit_log = AsyncMock()

        settings = SimpleNamespace(
            job_temp_root=None,
            operator_youtube_proxy_url=proxy_url,
            operator_terabox_proxy_url=proxy_url,
            operator_cookies_path=None,
        )
        registry = CompatibilityRegistry.load_from_manifests()

        msg = MagicMock(spec=Message)
        msg.from_user = SimpleNamespace(id=111)
        msg.bot = bot
        msg.answer = AsyncMock()
        msg.edit_text = AsyncMock()

        started_at = time.time() - 3720
        await handle_admin_stats(
            msg,
            admin_repo=admin_repo,
            redis_client=redis,
            compat_registry=registry,
            settings=settings,
            bot_started_at=started_at,
        )
        card = msg.answer.call_args.args[0]
        assert "Media Saveo Control Center" in card
        assert "Audience &amp; Groups" in card
        assert "Users: <b>120</b> · DAU (24h): <b>35</b>" in card
        assert "Groups: <b>8</b> · Active (24h): <b>3</b>" in card
        assert "Group Downloads: <b>45</b> (Today: <b>7</b>)" in card
        assert "Jobs (24h): <b>80</b> · Done: <b>75</b> · Failed: <b>2</b> (2.5%)" in card
        assert "Speed: <code>412.5 Mbps</code>" in card
        assert f"YT Proxy: ✅ <code>{proxy_url}</code>" in card
        assert f"TeraBox Proxy: ✅ <code>{proxy_url}</code>" in card

        # Refresh callback appends UPDATED footer
        cb = MagicMock(spec=CallbackQuery)
        cb.from_user = SimpleNamespace(id=111)
        cb.bot = bot
        cb.message = msg
        cb.answer = AsyncMock()
        cb.data = "adm:stats"
        await handle_admin_callback(
            cb,
            admin_repo=admin_repo,
            redis_client=redis,
            compat_registry=registry,
            settings=settings,
            bot_started_at=started_at,
        )
        refreshed = msg.edit_text.call_args.args[0]
        assert "✅ <b>UPDATED</b> · Admin <code>111</code>" in refreshed
    finally:
        server.close()
        await server.wait_closed()


def test_youtube_and_terabox_providers_wire_socks5_proxies() -> None:
    proxy = "socks5://127.0.0.1:40000"
    yt = YtDlpAdapter(operator_youtube_proxy_url=proxy)
    yt_opts = yt._base_ydl_opts(target_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert yt_opts["proxy"] == proxy

    non_yt_opts = yt._base_ydl_opts(target_url="https://www.instagram.com/reel/abc/")
    assert "proxy" not in non_yt_opts

    tb = TeraboxProvider(operator_terabox_proxy_url=proxy)
    assert tb._operator_terabox_proxy_url == proxy


def test_format_uptime_ranges() -> None:
    now = 1_000_000.0
    assert format_uptime(now - 45, now_ts=now) == "45s"
    assert format_uptime(now - 135, now_ts=now) == "2m 15s"
    assert format_uptime(now - 7320, now_ts=now) == "2h 2m"
    assert format_uptime(now - 90_060, now_ts=now) == "1d 1h 1m"
