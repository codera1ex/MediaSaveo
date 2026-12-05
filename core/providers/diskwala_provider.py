"""SSRF-hardened DiskWala (diskwala.com and mirror/short links) provider adapter."""

import asyncio
import contextlib
import html as html_lib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from core.contracts.media import (
    DiscoveryCountKind,
    DiscoveryResult,
    MediaFormat,
    MediaItem,
    OutputKind,
    ProcessingRequest,
)
from core.errors.taxonomy import ErrorCode, MediaSaveoError
from core.logging import get_logger
from core.providers.base import BaseProviderAdapter, ProgressCallback
from core.providers.webpage_fallback import DEFAULT_BROWSER_HEADERS
from core.security.redactor import redact_sensitive_text, redact_url
from core.security.ssrf import (
    SSRFError,
    ValidatedTarget,
    validate_redirect_hop,
    validate_url,
    verify_pinned_ip,
)
from core.security.url_normalizer import normalize_url

logger = get_logger("core.providers.diskwala")

DISKWALA_DOMAINS: frozenset[str] = frozenset(
    {
        "diskwala.com",
        "diskwala.in",
        "diskwala.net",
        "diskwala.org",
        "diskwala.co",
        "dwlink.in",
    }
)

_SHARE_PATH_RE = re.compile(
    r"^/(?:app|share|file|video|watch|v|s|d)/([A-Za-z0-9_-]{3,128})(?:/|$)",
    re.IGNORECASE,
)
_NEXT_DATA_RE = re.compile(
    r"<script[^>]+id=[\"']__NEXT_DATA__[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_META_TAG_RE = re.compile(
    r"<meta\s+[^>]*?(?:property|name)=[\"']([^\"']+)[\"'][^>]*?content=[\"']([^\"']*)[\"'][^>]*>",
    re.IGNORECASE,
)
_META_TAG_REV_RE = re.compile(
    r"<meta\s+[^>]*?content=[\"']([^\"']*)[\"'][^>]*?(?:property|name)=[\"']([^\"']+)[\"'][^>]*>",
    re.IGNORECASE,
)
_VIDEO_SRC_RE = re.compile(
    r"<(?:video|source)[^>]+src=[\"'](https?://[^\"']+)[\"']",
    re.IGNORECASE,
)
_JSON_MEDIA_URL_RE = re.compile(
    r"\"(?:dlink|download_url|downloadUrl|video_url|videoUrl|stream_url|streamUrl|file_url|fileUrl|media_url|mediaUrl)\"\s*:\s*\"(https?:\\?/\\?/[^\"\\]+(?:\\.[^\"\\]+)*)\"",
    re.IGNORECASE,
)
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

_RESTRICTED_MARKERS = (
    "need verify",
    "captcha",
    "access denied",
    "private file",
    "password required",
    "login required",
    "unauthorized",
)
_EXPIRED_MARKERS = (
    "file not found",
    "link expired",
    "has been deleted",
    "no longer available",
    "invalid link",
)

_EXT_TO_OUTPUT: dict[str, tuple[OutputKind, bool]] = {
    ".mp4": (OutputKind.VIDEO_MP4, False),
    ".m4v": (OutputKind.VIDEO_MP4, False),
    ".mov": (OutputKind.VIDEO_MP4, False),
    ".webm": (OutputKind.VIDEO_MP4, False),
    ".mkv": (OutputKind.VIDEO_MP4, False),
    ".mp3": (OutputKind.AUDIO_MP3, True),
    ".m4a": (OutputKind.AUDIO_M4A, True),
    ".ogg": (OutputKind.VOICE_OPUS, True),
    ".opus": (OutputKind.VOICE_OPUS, True),
    ".jpg": (OutputKind.IMAGE, False),
    ".jpeg": (OutputKind.IMAGE, False),
    ".png": (OutputKind.IMAGE, False),
    ".webp": (OutputKind.IMAGE, False),
}

_MIME_TO_EXT: dict[str, str] = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


def is_diskwala_url(url: str) -> bool:
    """Return True strictly when url points to a recognized DiskWala host."""
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned:
        return False
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return False

    if parts.scheme.lower() not in {"http", "https"}:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return False
    return any(host == domain or host.endswith(f".{domain}") for domain in DISKWALA_DOMAINS)


def extract_diskwala_id(url: str) -> str | None:
    """Extract the share/file identifier from a DiskWala URL if present."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    match = _SHARE_PATH_RE.match(parts.path or "")
    if match:
        return match.group(1)
    qs = parse_qs(parts.query)
    for key in ("id", "file_id", "share_id", "s"):
        vals = qs.get(key)
        if vals and vals[0].strip():
            return vals[0].strip()
    return None


def _guess_extension(url: str, content_type: str | None = None) -> str:
    path = urlsplit(url).path.lower()
    for ext in _EXT_TO_OUTPUT:
        if path.endswith(ext):
            return ext
    if content_type:
        mime = content_type.split(";", 1)[0].strip().lower()
        if mime in _MIME_TO_EXT:
            return _MIME_TO_EXT[mime]
    return ".mp4"


def _walk_json_for_media(payload: Any) -> tuple[str | None, str | None, int | None]:
    """Recursively extract (media_url, title, size_bytes) from nested JSON structures."""
    found_url: str | None = None
    found_title: str | None = None
    found_size: int | None = None

    def _visit(node: Any) -> None:
        nonlocal found_url, found_title, found_size
        if isinstance(node, dict):
            for key in (
                "dlink",
                "download_url",
                "downloadUrl",
                "video_url",
                "videoUrl",
                "stream_url",
                "streamUrl",
                "file_url",
                "fileUrl",
                "media_url",
                "mediaUrl",
                "url",
            ):
                val = node.get(key)
                if (
                    isinstance(val, str)
                    and val.startswith(("http://", "https://"))
                    and not found_url
                ):
                    found_url = val.strip()
            for tkey in ("file_name", "fileName", "filename", "title", "name"):
                tval = node.get(tkey)
                if isinstance(tval, str) and tval.strip() and not found_title:
                    found_title = tval.strip()
            for skey in ("size", "file_size", "fileSize", "filesize", "size_bytes"):
                sval = node.get(skey)
                if isinstance(sval, int) and sval > 0 and found_size is None:
                    found_size = sval
                elif isinstance(sval, str) and sval.isdigit() and found_size is None:
                    parsed_size = int(sval)
                    if parsed_size > 0:
                        found_size = parsed_size
            for child in node.values():
                _visit(child)
        elif isinstance(node, list):
            for item in node:
                _visit(item)

    _visit(payload)
    return found_url, found_title, found_size


def _extract_meta_map(html_text: str) -> dict[str, str]:
    meta: dict[str, str] = {}
    for match in _META_TAG_RE.finditer(html_text):
        meta[match.group(1).strip().lower()] = html_lib.unescape(match.group(2).strip())
    for match in _META_TAG_REV_RE.finditer(html_text):
        meta[match.group(2).strip().lower()] = html_lib.unescape(match.group(1).strip())
    return meta


class DiskWalaProvider(BaseProviderAdapter):
    """Async SSRF-hardened extractor and streaming downloader for DiskWala links."""

    provider_id = "diskwala"

    def __init__(
        self,
        *,
        proxy_url: str | None = None,
        allow_non_standard_ports: bool = False,
        max_redirect_hops: int = 5,
        max_file_size_bytes: int = 2_097_152_000,
        request_timeout_seconds: float = 20.0,
        download_timeout_seconds: float = 900.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._proxy_url = (
            proxy_url.strip() if isinstance(proxy_url, str) and proxy_url.strip() else None
        )
        self._allow_non_standard_ports = allow_non_standard_ports
        self._max_redirect_hops = max_redirect_hops
        self._max_file_size_bytes = max_file_size_bytes
        self._request_timeout_seconds = request_timeout_seconds
        self._download_timeout_seconds = download_timeout_seconds
        self._http_client = http_client
        self._clients_by_loop: dict[int, httpx.AsyncClient] = {}

    def can_handle(self, url: str) -> bool:
        return is_diskwala_url(url)

    def _acquire_client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        client = self._clients_by_loop.get(loop_id)
        if client is not None and not client.is_closed:
            return client
        timeout = httpx.Timeout(
            connect=10.0,
            read=self._request_timeout_seconds,
            write=10.0,
            pool=5.0,
        )
        limits = httpx.Limits(max_connections=20, max_keepalive_connections=10)
        try:
            client = httpx.AsyncClient(
                timeout=timeout,
                limits=limits,
                proxy=self._proxy_url,
            )
        except ImportError as exc:
            raise MediaSaveoError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "SOCKS proxy support requires socksio.",
                user_message="Proxy dependency is unavailable on the server.",
            ) from exc
        self._clients_by_loop[loop_id] = client
        return client

    async def aclose(self) -> None:
        """Close any pooled AsyncClient instances created by this provider."""
        for client in list(self._clients_by_loop.values()):
            if not client.is_closed:
                with contextlib.suppress(Exception):
                    await client.aclose()
        self._clients_by_loop.clear()

    async def _get_with_ssrf_redirects(
        self,
        client: httpx.AsyncClient,
        url: str,
    ) -> tuple[ValidatedTarget, httpx.Response]:
        target = await validate_url(
            url,
            allow_non_standard_ports=self._allow_non_standard_ports,
        )
        current_url = target.url
        for hop in range(1, self._max_redirect_hops + 2):
            if self._proxy_url is None:
                await verify_pinned_ip(target)
            headers = dict(DEFAULT_BROWSER_HEADERS)
            response = await client.get(
                current_url,
                headers=headers,
                follow_redirects=False,
            )
            if response.is_redirect and "location" in response.headers:
                target = await validate_redirect_hop(
                    response.headers["location"],
                    current_url,
                    hop_count=hop,
                    max_hops=self._max_redirect_hops,
                    allow_non_standard_ports=self._allow_non_standard_ports,
                )
                current_url = target.url
                continue
            return target, response
        raise SSRFError("TOO_MANY_REDIRECTS", "Exceeded maximum redirect hops.")

    def _check_http_errors(self, status_code: int, body_lower: str) -> None:
        if status_code in {401, 403}:
            raise MediaSaveoError(
                ErrorCode.ACCESS_RESTRICTED,
                f"DiskWala returned HTTP {status_code}.",
            )
        if status_code in {404, 410}:
            raise MediaSaveoError(
                ErrorCode.NO_MEDIA_FOUND,
                f"DiskWala link not found (HTTP {status_code}).",
                user_message="This DiskWala link is invalid, expired, or has been removed.",
            )
        if status_code == 429 or status_code >= 500:
            raise MediaSaveoError(
                ErrorCode.SOURCE_UNAVAILABLE,
                f"DiskWala upstream unavailable (HTTP {status_code}).",
            )
        if status_code >= 400:
            raise MediaSaveoError(
                ErrorCode.SOURCE_UNAVAILABLE,
                f"DiskWala returned HTTP {status_code}.",
            )
        if any(marker in body_lower for marker in _RESTRICTED_MARKERS):
            raise MediaSaveoError(
                ErrorCode.ACCESS_RESTRICTED,
                "DiskWala indicated private or verification-gated content.",
            )
        if any(marker in body_lower for marker in _EXPIRED_MARKERS):
            raise MediaSaveoError(
                ErrorCode.NO_MEDIA_FOUND,
                "DiskWala indicated file is expired or deleted.",
                user_message="This DiskWala link is invalid, expired, or has been removed.",
            )

    def _parse_discovery_response(
        self,
        *,
        response: httpx.Response,
        page_url: str,
    ) -> tuple[str, str, int | None, str | None]:
        """Extract (media_url, title, size_bytes, thumbnail_url) from JSON or HTML."""
        content_type = response.headers.get("content-type", "").lower()
        body_text = response.text
        body_lower = body_text[:8192].lower()

        self._check_http_errors(response.status_code, body_lower)

        media_url: str | None = None
        title: str | None = None
        size_bytes: int | None = None
        thumbnail_url: str | None = None

        if "application/json" in content_type or body_text.lstrip().startswith("{"):
            with contextlib.suppress(ValueError):
                payload = json.loads(body_text)
                if isinstance(payload, dict) and payload.get("status") is False:
                    msg = str(payload.get("message") or payload.get("error") or "").lower()
                    if any(tok in msg for tok in ("private", "auth", "verify", "forbidden")):
                        raise MediaSaveoError(
                            ErrorCode.ACCESS_RESTRICTED, "DiskWala access denied."
                        )
                    raise MediaSaveoError(
                        ErrorCode.NO_MEDIA_FOUND,
                        "DiskWala API returned status=false.",
                        user_message="This DiskWala link is invalid, expired, or has been removed.",
                    )
                media_url, title, size_bytes = _walk_json_for_media(payload)

        if media_url is None:
            next_match = _NEXT_DATA_RE.search(body_text)
            if next_match:
                with contextlib.suppress(ValueError):
                    next_payload = json.loads(next_match.group(1))
                    media_url, next_title, next_size = _walk_json_for_media(next_payload)
                    title = title or next_title
                    size_bytes = size_bytes or next_size

        meta = _extract_meta_map(body_text)
        thumbnail_url = meta.get("og:image") or meta.get("twitter:image")
        if not title:
            title = meta.get("og:title") or meta.get("twitter:title")
        if not title:
            tmatch = _TITLE_TAG_RE.search(body_text)
            if tmatch:
                title = html_lib.unescape(re.sub(r"\s+", " ", tmatch.group(1)).strip())

        if media_url is None:
            for mkey in ("og:video:secure_url", "og:video:url", "og:video"):
                candidate = meta.get(mkey)
                if candidate:
                    media_url = urljoin(page_url, candidate)
                    break

        if media_url is None:
            src_match = _VIDEO_SRC_RE.search(body_text)
            if src_match:
                media_url = urljoin(page_url, html_lib.unescape(src_match.group(1)))

        if media_url is None:
            json_match = _JSON_MEDIA_URL_RE.search(body_text)
            if json_match:
                media_url = json_match.group(1).replace("\\/", "/")

        if not media_url:
            raise MediaSaveoError(
                ErrorCode.NO_MEDIA_FOUND,
                "No downloadable media URL found in DiskWala response.",
            )

        clean_title = title or f"DiskWala {extract_diskwala_id(page_url) or 'Video'}"
        return media_url, clean_title[:512], size_bytes, thumbnail_url

    async def discover(self, url: str, *, max_items: int = 25) -> DiscoveryResult:
        _ = max_items
        if not is_diskwala_url(url):
            raise MediaSaveoError(ErrorCode.INVALID_URL, "Not a supported DiskWala URL.")

        try:
            norm = normalize_url(url)
            client = self._acquire_client()
            target, response = await self._get_with_ssrf_redirects(client, norm.normalized_url)
        except SSRFError as exc:
            code = (
                ErrorCode.INVALID_URL
                if exc.reason_code in {"INVALID_URL", "INVALID_SCHEME"}
                else ErrorCode.UNSAFE_DESTINATION
            )
            raise MediaSaveoError(code, str(exc)) from exc
        except ValueError as exc:
            raise MediaSaveoError(ErrorCode.INVALID_URL, str(exc)) from exc
        except httpx.TimeoutException as exc:
            raise MediaSaveoError(ErrorCode.JOB_TIMEOUT, redact_sensitive_text(str(exc))) from exc
        except httpx.HTTPError as exc:
            logger.warning(
                "diskwala_discover_http_error",
                url=redact_url(url),
                error=redact_sensitive_text(str(exc)),
            )
            raise MediaSaveoError(
                ErrorCode.SOURCE_UNAVAILABLE,
                redact_sensitive_text(str(exc)),
            ) from exc

        media_url, title, size_bytes, thumb_url = self._parse_discovery_response(
            response=response,
            page_url=target.url,
        )

        try:
            validated_media = await validate_url(
                media_url,
                allow_non_standard_ports=self._allow_non_standard_ports,
            )
        except SSRFError as exc:
            raise MediaSaveoError(ErrorCode.UNSAFE_DESTINATION, str(exc)) from exc

        if size_bytes is not None and size_bytes > self._max_file_size_bytes:
            raise MediaSaveoError(
                ErrorCode.FILE_TOO_LARGE,
                f"DiskWala file size {size_bytes} exceeds limit.",
            )

        ext = _guess_extension(validated_media.url)
        output_kind, is_audio = _EXT_TO_OUTPUT.get(ext, (OutputKind.VIDEO_MP4, False))
        fmt_ext = ext.lstrip(".")
        fmt = MediaFormat(
            format_id="diskwala_best",
            format_signature=f"diskwala_{fmt_ext}",
            label=f"DiskWala {fmt_ext.upper()}",
            ext=fmt_ext,
            output_kind=output_kind,
            filesize_bytes=size_bytes,
            is_audio_only=is_audio,
            needs_merge=False,
            direct_url=validated_media.url,
        )
        item = MediaItem(
            item_index=0,
            source_id=extract_diskwala_id(norm.normalized_url),
            title=title,
            source_url=norm.normalized_url,
            webpage_url=norm.normalized_url,
            thumbnail_url=thumb_url,
            uploader="DiskWala",
            formats=[fmt],
        )
        return DiscoveryResult(
            provider_id=self.provider_id,
            normalized_url=norm.normalized_url,
            url_hash=norm.url_hash,
            count_kind=DiscoveryCountKind.SINGLE,
            items=[item],
            total_available_count=1,
        )

    async def download(
        self,
        request: ProcessingRequest,
        workspace_dir: Path,
        *,
        progress_cb: ProgressCallback | None = None,
    ) -> Path:
        media_url = request.selected_format.direct_url
        if not media_url:
            discovered = await self.discover(request.source_url, max_items=1)
            if not discovered.items or not discovered.items[0].formats:
                raise MediaSaveoError(ErrorCode.NO_MEDIA_FOUND, "No DiskWala media URL found.")
            media_url = discovered.items[0].formats[0].direct_url
        if not media_url:
            raise MediaSaveoError(ErrorCode.FORMAT_UNAVAILABLE, "DiskWala download URL missing.")

        try:
            target = await validate_url(
                media_url,
                allow_non_standard_ports=self._allow_non_standard_ports,
            )
            if self._proxy_url is None:
                await verify_pinned_ip(target)
        except SSRFError as exc:
            raise MediaSaveoError(ErrorCode.UNSAFE_DESTINATION, str(exc)) from exc

        ext = (request.selected_format.ext or "mp4").lstrip(".")
        dest_path = workspace_dir / f"diskwala_media.{ext}"
        part_path = workspace_dir / f".diskwala_media.{ext}.part"
        part_path.unlink(missing_ok=True)

        async def _stream() -> None:
            nonlocal target
            client = self._acquire_client()
            current_url = target.url
            for hop in range(1, self._max_redirect_hops + 2):
                if self._proxy_url is None:
                    await verify_pinned_ip(target)
                headers = dict(DEFAULT_BROWSER_HEADERS)
                headers["Referer"] = request.source_url
                async with client.stream(
                    "GET",
                    current_url,
                    headers=headers,
                    follow_redirects=False,
                ) as resp:
                    if resp.is_redirect and "location" in resp.headers:
                        try:
                            target = await validate_redirect_hop(
                                resp.headers["location"],
                                current_url,
                                hop_count=hop,
                                max_hops=self._max_redirect_hops,
                                allow_non_standard_ports=self._allow_non_standard_ports,
                            )
                        except SSRFError as exc:
                            raise MediaSaveoError(ErrorCode.UNSAFE_DESTINATION, str(exc)) from exc
                        current_url = target.url
                        continue

                    if resp.status_code in {401, 403}:
                        raise MediaSaveoError(
                            ErrorCode.ACCESS_RESTRICTED,
                            f"DiskWala download blocked (HTTP {resp.status_code}).",
                        )
                    if resp.status_code in {404, 410}:
                        raise MediaSaveoError(
                            ErrorCode.NO_MEDIA_FOUND,
                            f"DiskWala media expired (HTTP {resp.status_code}).",
                        )
                    if resp.status_code >= 400:
                        raise MediaSaveoError(
                            ErrorCode.SOURCE_UNAVAILABLE,
                            f"DiskWala download failed with HTTP {resp.status_code}.",
                        )

                    total_raw = resp.headers.get("content-length")
                    total_bytes = int(total_raw) if total_raw and total_raw.isdigit() else None
                    max_allowed = min(self._max_file_size_bytes, request.max_file_size_bytes)
                    if total_bytes is not None and total_bytes > max_allowed:
                        raise MediaSaveoError(
                            ErrorCode.FILE_TOO_LARGE,
                            "DiskWala media exceeds maximum file size.",
                        )

                    bytes_written = 0
                    with part_path.open("wb") as handle:
                        async for chunk in resp.aiter_bytes(chunk_size=65_536):
                            bytes_written += len(chunk)
                            if bytes_written > max_allowed:
                                raise MediaSaveoError(
                                    ErrorCode.FILE_TOO_LARGE,
                                    "Streamed DiskWala media exceeded maximum file size.",
                                )
                            handle.write(chunk)
                            if progress_cb is not None:
                                await progress_cb(bytes_written, total_bytes)
                    return

            raise MediaSaveoError(ErrorCode.UNSAFE_DESTINATION, "Exceeded maximum redirect hops.")

        try:
            await asyncio.wait_for(_stream(), timeout=self._download_timeout_seconds)
        except TimeoutError as exc:
            part_path.unlink(missing_ok=True)
            raise MediaSaveoError(ErrorCode.JOB_TIMEOUT, "DiskWala download timed out.") from exc
        except asyncio.CancelledError:
            part_path.unlink(missing_ok=True)
            raise
        except MediaSaveoError:
            part_path.unlink(missing_ok=True)
            raise
        except httpx.TimeoutException as exc:
            part_path.unlink(missing_ok=True)
            raise MediaSaveoError(ErrorCode.JOB_TIMEOUT, redact_sensitive_text(str(exc))) from exc
        except httpx.HTTPError as exc:
            part_path.unlink(missing_ok=True)
            logger.warning(
                "diskwala_download_http_error",
                url=redact_url(request.source_url),
                error=redact_sensitive_text(str(exc)),
            )
            raise MediaSaveoError(
                ErrorCode.SOURCE_UNAVAILABLE,
                redact_sensitive_text(str(exc)),
            ) from exc

        if not part_path.exists() or part_path.stat().st_size == 0:
            part_path.unlink(missing_ok=True)
            raise MediaSaveoError(ErrorCode.PROCESSING_FAILED, "Downloaded DiskWala file is empty.")

        part_path.replace(dest_path)
        return dest_path
