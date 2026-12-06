"""Async live system, Telegram API, Redis, bandwidth, and SOCKS5 proxy telemetry probes."""

import asyncio
import contextlib
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
from aiogram import Bot
from redis.asyncio import Redis

from core.config import Settings

_MODULE_STARTED_AT = time.time()
_SPEED_CACHE_TTL_SECONDS = 300.0
_SPEED_CACHE: tuple[float, float] | None = None


@dataclass(slots=True)
class ProxyProbeResult:
    """Result of a live TCP/SOCKS5 proxy health & latency probe."""

    ok: bool
    label: str
    latency_ms: int | None


@dataclass(slots=True)
class AdminTelemetry:
    """Live host, API, Redis, disk, bandwidth, and proxy metrics."""

    uptime: str
    telegram_api_ms: int | None
    redis_ping_ms: int | None
    speed_mbps: float
    free_gb: float
    used_pct: float
    tmp_mb: float
    yt_proxy: ProxyProbeResult
    terabox_proxy: ProxyProbeResult


def clear_telemetry_caches() -> None:
    """Clear cached bandwidth measurement (for tests)."""
    global _SPEED_CACHE
    _SPEED_CACHE = None


def format_uptime(started_at: float | None, *, now_ts: float | None = None) -> str:
    """Format elapsed uptime concisely as Xd Xh Xm / Xh Xm / Xm Xs."""
    base = started_at if started_at is not None else _MODULE_STARTED_AT
    now = now_ts if now_ts is not None else time.time()
    total_sec = max(0, int(now - base))
    days, rem = divmod(total_sec, 86_400)
    hours, rem = divmod(rem, 3_600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


async def probe_proxy(
    proxy_url: str | None,
    *,
    timeout_seconds: float = 1.5,
) -> ProxyProbeResult:
    """Perform a live TCP + SOCKS5 greeting handshake probe against proxy_url."""
    cleaned = (proxy_url or "").strip()
    if not cleaned:
        return ProxyProbeResult(ok=False, label="not configured", latency_ms=None)

    parsed = urlparse(cleaned)
    host = parsed.hostname
    if not host:
        return ProxyProbeResult(ok=False, label=cleaned, latency_ms=None)
    port = parsed.port or (1080 if (parsed.scheme or "").startswith("socks") else 8080)
    scheme = (parsed.scheme or "").lower()

    t0 = time.perf_counter()
    writer: asyncio.StreamWriter | None = None
    try:
        reader, sock_writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout_seconds,
        )
        writer = sock_writer
        if scheme.startswith("socks5"):
            sock_writer.write(b"\x05\x01\x00")
            await asyncio.wait_for(sock_writer.drain(), timeout=timeout_seconds)
            resp = await asyncio.wait_for(reader.readexactly(2), timeout=timeout_seconds)
            if len(resp) != 2 or resp[0] != 0x05:
                ms = round((time.perf_counter() - t0) * 1000)
                return ProxyProbeResult(ok=False, label=cleaned, latency_ms=ms)
        ms = round((time.perf_counter() - t0) * 1000)
        return ProxyProbeResult(ok=True, label=cleaned, latency_ms=ms)
    except Exception:
        return ProxyProbeResult(ok=False, label=cleaned, latency_ms=None)
    finally:
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()


async def measure_telegram_ping_ms(
    bot: Bot | None,
    *,
    timeout_seconds: float = 2.5,
) -> int | None:
    """Measure Telegram Bot API getMe RTT in milliseconds."""
    if bot is None:
        return None
    get_me = getattr(bot, "get_me", None)
    if not callable(get_me):
        return None
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(get_me(), timeout=timeout_seconds)
        return round((time.perf_counter() - t0) * 1000)
    except Exception:
        return None


async def measure_redis_ping_ms(
    redis_client: Redis | None,
    *,
    timeout_seconds: float = 1.5,
) -> int | None:
    """Measure Redis PING RTT in milliseconds."""
    if redis_client is None:
        return None
    t0 = time.perf_counter()
    try:
        pong = await asyncio.wait_for(redis_client.ping(), timeout=timeout_seconds)
        if not pong:
            return None
        return round((time.perf_counter() - t0) * 1000)
    except Exception:
        return None


def _sync_disk_metrics(temp_root: Path | None) -> tuple[float, float, float]:
    target = temp_root if temp_root is not None and temp_root.exists() else Path(".")
    usage = shutil.disk_usage(target)
    free_gb = round(usage.free / (1024**3), 1)
    used_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0
    tmp_bytes = 0
    if temp_root is not None and temp_root.exists() and temp_root.is_dir():
        with contextlib.suppress(OSError):
            for entry in temp_root.rglob("*"):
                with contextlib.suppress(OSError):
                    if entry.is_file():
                        tmp_bytes += entry.stat().st_size
    tmp_mb = round(tmp_bytes / (1024**2), 1)
    return free_gb, used_pct, tmp_mb


async def measure_cached_bandwidth_mbps(*, ttl_seconds: float = _SPEED_CACHE_TTL_SECONDS) -> float:
    """Return cached download bandwidth in Mbps, refreshing with a brief bounded probe."""
    global _SPEED_CACHE
    now = time.monotonic()
    if _SPEED_CACHE is not None and (now - _SPEED_CACHE[0]) < ttl_seconds:
        return _SPEED_CACHE[1]

    mbps = 0.0
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get("https://speed.cloudflare.com/__down?bytes=250000")
            elapsed = max(0.001, time.perf_counter() - t0)
            if resp.status_code == 200 and resp.content:
                mbps = round((len(resp.content) * 8.0) / (elapsed * 1_000_000.0), 1)
    except Exception:
        mbps = 0.0

    _SPEED_CACHE = (now, mbps)
    return mbps


async def collect_live_telemetry(
    *,
    bot: Bot | None = None,
    redis_client: Redis | None = None,
    settings: Settings | None = None,
    bot_started_at: float | None = None,
) -> AdminTelemetry:
    """Collect all Control Center live metrics concurrently without blocking."""
    temp_root = getattr(settings, "job_temp_root", None) if settings is not None else None
    yt_proxy_url = (
        getattr(settings, "operator_youtube_proxy_url", None) if settings is not None else None
    )
    tb_proxy_url = (
        getattr(settings, "operator_terabox_proxy_url", None) if settings is not None else None
    )

    tg_ms, redis_ms, disk_vals, speed_mbps, yt_probe, tb_probe = await asyncio.gather(
        measure_telegram_ping_ms(bot),
        measure_redis_ping_ms(redis_client),
        asyncio.to_thread(_sync_disk_metrics, temp_root),
        measure_cached_bandwidth_mbps(),
        probe_proxy(yt_proxy_url),
        probe_proxy(tb_proxy_url),
    )
    free_gb, used_pct, tmp_mb = disk_vals
    return AdminTelemetry(
        uptime=format_uptime(bot_started_at),
        telegram_api_ms=tg_ms,
        redis_ping_ms=redis_ms,
        speed_mbps=speed_mbps,
        free_gb=free_gb,
        used_pct=used_pct,
        tmp_mb=tmp_mb,
        yt_proxy=yt_probe,
        terabox_proxy=tb_probe,
    )
