"""Concurrent HTTP byte-range downloader with automatic single-stream fallback."""

import asyncio
import contextlib
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx

from core.errors.taxonomy import ErrorCode, MediaSaveoError

RANGE_MIN_SIZE_BYTES = 16 * 1024 * 1024  # 16 MB threshold for parallel byte-range chunks
RANGE_CHUNK_SIZE_BYTES = 4 * 1024 * 1024  # 4 MB per chunk / read buffer
DEFAULT_RANGE_CONCURRENCY = 4

ProgressCallback = Callable[[int, int | None], Awaitable[None]]


def _parse_content_range_total(header_val: str | None) -> int | None:
    if not header_val or "/" not in header_val:
        return None
    total_part = header_val.rsplit("/", 1)[-1].strip()
    if total_part.isdigit():
        val = int(total_part)
        return val if val > 0 else None
    return None


async def probe_range_support(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
) -> int | None:
    """Return total byte length if server responds 206 Partial Content to Range: bytes=0-0."""
    probe_headers = dict(headers)
    probe_headers["Range"] = "bytes=0-0"
    try:
        async with client.stream(
            "GET",
            url,
            headers=probe_headers,
            follow_redirects=False,
        ) as resp:
            if resp.status_code != 206:
                return None
            if resp.headers.get("accept-ranges", "").strip().lower() == "none":
                return None
            return _parse_content_range_total(resp.headers.get("content-range"))
    except httpx.HTTPError:
        return None


async def download_ranges_to_file(
    client: httpx.AsyncClient,
    url: str,
    dest_path: Path,
    *,
    total_bytes: int,
    headers: dict[str, str],
    concurrency: int = DEFAULT_RANGE_CONCURRENCY,
    chunk_size: int = RANGE_CHUNK_SIZE_BYTES,
    progress_cb: ProgressCallback | None = None,
    workspace_dir: Path | None = None,
) -> bool:
    """Download [0, total_bytes) in concurrent HTTP Range chunks; return False to fall back."""
    if total_bytes < RANGE_MIN_SIZE_BYTES:
        return False

    ranges: list[tuple[int, int]] = []
    pos = 0
    while pos < total_bytes:
        end = min(total_bytes - 1, pos + chunk_size - 1)
        ranges.append((pos, end))
        pos = end + 1

    with dest_path.open("wb") as handle:
        handle.truncate(total_bytes)

    sem = asyncio.Semaphore(max(1, min(8, concurrency)))
    write_lock = asyncio.Lock()
    bytes_done = 0
    last_touch = time.monotonic()

    async def _fetch_chunk(start: int, end: int) -> bool:
        nonlocal bytes_done, last_touch
        req_headers = dict(headers)
        req_headers["Range"] = f"bytes={start}-{end}"
        async with sem, client.stream(
            "GET",
            url,
            headers=req_headers,
            follow_redirects=False,
        ) as resp:
            if resp.status_code != 206:
                return False
            offset = start
            async for data in resp.aiter_bytes(chunk_size=RANGE_CHUNK_SIZE_BYTES):
                if not data:
                    continue
                async with write_lock:
                    with dest_path.open("r+b") as fh:
                        fh.seek(offset)
                        fh.write(data)
                    offset += len(data)
                    bytes_done += len(data)
                    if workspace_dir is not None:
                        now_m = time.monotonic()
                        if (now_m - last_touch) >= 60.0:
                            with contextlib.suppress(OSError):
                                os.utime(workspace_dir, None)
                            last_touch = now_m
                if progress_cb is not None:
                    await progress_cb(min(bytes_done, total_bytes), total_bytes)
        return True

    try:
        results = await asyncio.gather(*(_fetch_chunk(s, e) for s, e in ranges))
    except (httpx.HTTPError, OSError):
        with contextlib.suppress(OSError):
            dest_path.unlink()
        return False

    if not all(results):
        with contextlib.suppress(OSError):
            dest_path.unlink()
        return False

    if not dest_path.exists() or dest_path.stat().st_size != total_bytes:
        raise MediaSaveoError(
            ErrorCode.PROCESSING_FAILED,
            "Parallel range download produced an incomplete file.",
        )
    return True
