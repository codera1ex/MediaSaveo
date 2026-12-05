"""SSRF-hardened DiskWala resolver (api2.diskwala.net + AES-256-GCM + Telethon Mini App auth)."""

import asyncio
import contextlib
import hashlib
import json
import re
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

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

DEFAULT_DISKWALA_API_BASE_URL = "https://api2.diskwala.net/api/diskwala"
DEFAULT_DISKWALA_AES_KEY_HEX = "e7109544dab612bd5b80b8a427ac474ba5541b9efff7a4ca1c8ef85df2489c23"
DEFAULT_DISKWALA_BOT_USERNAME = "sky577bot"
DEFAULT_DISKWALA_APP_SHORT_NAME = "open"
_TOKEN_CACHE_TTL_SECONDS = 3600.0

_DISKWALA_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)*diskwala\.[a-z]{2,}$", re.IGNORECASE)
_DISKWALA_EXTRA_HOSTS = frozenset({"dwlink.in"})
_TELEGRAM_HOSTS = frozenset({"t.me", "telegram.me"})

_DISKWALA_PATH_RE = re.compile(
    r"^/(?:app|sharing/link|share|file|video|watch|view|v|f|s|d)(?:/|$)",
    re.IGNORECASE,
)
_HEX24_RE = re.compile(r"(?:^|/)([0-9a-fA-F]{24})(?:/|$)")
_SHARE_ID_RE = re.compile(
    r"^/(?:app|sharing/link|share|file|video|watch|view|v|f|s|d)/([A-Za-z0-9_-]{3,128})(?:/|$)",
    re.IGNORECASE,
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


# ---------------------------------------------------------------------------
# Dedicated background thread event loop + thread-safe TTL cache for Telethon
# ---------------------------------------------------------------------------

_BG_LOOP_LOCK = threading.Lock()
_BG_LOOP: asyncio.AbstractEventLoop | None = None
_BG_THREAD: threading.Thread | None = None

_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_CACHE: dict[tuple[str, int, str, str], tuple[str, float]] = {}


def _get_telethon_bg_loop() -> asyncio.AbstractEventLoop:
    """Return a singleton background-thread event loop for Telethon calls."""
    global _BG_LOOP, _BG_THREAD
    with _BG_LOOP_LOCK:
        if _BG_LOOP is not None and _BG_LOOP.is_running():
            return _BG_LOOP
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _runner() -> None:
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        thread = threading.Thread(target=_runner, name="diskwala-telethon-loop", daemon=True)
        thread.start()
        ready.wait(timeout=5.0)
        _BG_LOOP = loop
        _BG_THREAD = thread
        return loop


def _token_cache_key(
    *,
    session_str: str,
    app_id: int,
    bot_username: str,
    app_short_name: str,
) -> tuple[str, int, str, str]:
    session_digest = hashlib.sha256(session_str.encode("utf-8")).hexdigest()[:24]
    return (
        session_digest,
        app_id,
        bot_username.strip().lstrip("@").lower(),
        app_short_name.strip().lower(),
    )


def clear_diskwala_token_cache() -> None:
    """Clear all cached Telethon Mini App tokens (primarily for tests)."""
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE.clear()


def _extract_webapp_init_data(webview_url: str) -> str:
    """Extract tgWebAppData bearer token from Telegram RequestAppWebView URL."""
    parts = urlsplit(webview_url)
    for raw in (parts.fragment, parts.query):
        if not raw:
            continue
        qs = parse_qs(raw, keep_blank_values=False)
        vals = qs.get("tgWebAppData")
        if vals and vals[0].strip():
            # Keep '=' and '&' unescaped while ensuring non-ASCII bytes are percent-encoded.
            return quote(vals[0].strip(), safe="=&%")
    raise MediaSaveoError(
        ErrorCode.ACCESS_RESTRICTED,
        "Telegram WebView URL did not contain tgWebAppData.",
    )


async def _fetch_telethon_miniapp_token_on_bg_loop(
    *,
    session_str: str,
    app_id: int,
    api_hash: str,
    bot_username: str,
    app_short_name: str,
) -> str:
    from telethon import TelegramClient  # type: ignore[import-untyped]
    from telethon.sessions import StringSession  # type: ignore[import-untyped]
    from telethon.tl.functions.messages import (  # type: ignore[import-untyped]
        RequestAppWebViewRequest,
    )
    from telethon.tl.types import (  # type: ignore[import-untyped]
        InputBotAppShortName,
        InputPeerSelf,
    )

    client = TelegramClient(StringSession(session_str), app_id, api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise MediaSaveoError(
                ErrorCode.ACCESS_RESTRICTED,
                "DiskWala Telethon user session is not authorized.",
            )
        bot_entity = await client.get_input_entity(bot_username.strip().lstrip("@"))
        app = InputBotAppShortName(bot_id=bot_entity, short_name=app_short_name.strip())
        res = await client(
            RequestAppWebViewRequest(
                peer=InputPeerSelf(),
                app=app,
                platform="android",
            )
        )
        webview_url = str(getattr(res, "url", "") or "")
        if not webview_url:
            raise MediaSaveoError(
                ErrorCode.ACCESS_RESTRICTED,
                "DiskWala Mini App WebView URL was empty.",
            )
        return _extract_webapp_init_data(webview_url)
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()


def _run_telethon_token_sync(
    *,
    session_str: str,
    app_id: int,
    api_hash: str,
    bot_username: str,
    app_short_name: str,
) -> str:
    bg_loop = _get_telethon_bg_loop()
    fut: Future[str] = asyncio.run_coroutine_threadsafe(
        _fetch_telethon_miniapp_token_on_bg_loop(
            session_str=session_str,
            app_id=app_id,
            api_hash=api_hash,
            bot_username=bot_username,
            app_short_name=app_short_name,
        ),
        bg_loop,
    )
    return fut.result(timeout=30.0)


# ---------------------------------------------------------------------------
# URL matching, ID extraction, and AES-256-GCM decryption
# ---------------------------------------------------------------------------


def is_diskwala_url(url: str) -> bool:
    """Return True strictly when url points to a recognized DiskWala or Mini App link."""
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

    if host in _TELEGRAM_HOSTS:
        qs = parse_qs(parts.query)
        return bool(
            (qs.get("startapp") and qs["startapp"][0].strip())
            or (qs.get("start") and qs["start"][0].strip())
        )

    if host == "miniapp.diskwala.net":
        return True

    if _DISKWALA_HOST_RE.match(host) or any(
        host == d or host.endswith(f".{d}") for d in _DISKWALA_EXTRA_HOSTS
    ):
        path = parts.path or ""
        if _DISKWALA_PATH_RE.match(path) or _HEX24_RE.search(path):
            return True
        qs = parse_qs(parts.query)
        return any(qs.get(k) and qs[k][0].strip() for k in ("id", "file_id", "share_id", "s"))

    return False


def extract_diskwala_id(url: str) -> str | None:
    """Extract a 24-hex ObjectId or DiskWala share/query ID from url."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    path = parts.path or ""
    hex_match = _HEX24_RE.search(path)
    if hex_match:
        return hex_match.group(1)
    match = _SHARE_ID_RE.match(path)
    if match:
        return match.group(1)
    qs = parse_qs(parts.query)
    for key in ("id", "file_id", "share_id", "s", "startapp", "start"):
        vals = qs.get(key)
        if vals and vals[0].strip():
            raw = vals[0].strip()
            tail_hex = re.search(r"([0-9a-fA-F]{24})$", raw)
            return tail_hex.group(1) if tail_hex else raw
    return None


def _decrypt_diskwala_response(
    obj: Any,
    *,
    aes_key_hex: str = DEFAULT_DISKWALA_AES_KEY_HEX,
) -> Any:
    """Decrypt a DiskWala AES-256-GCM `_x: true` envelope (`s`=IV, `h`=tag, `p`=ciphertext)."""
    if not isinstance(obj, dict) or obj.get("_x") is not True:
        return obj
    try:
        iv_hex = str(obj["s"])
        tag_hex = str(obj["h"])
        ct_hex = str(obj["p"])
        key = bytes.fromhex(aes_key_hex.strip())
        iv = bytes.fromhex(iv_hex)
        tag = bytes.fromhex(tag_hex)
        ciphertext = bytes.fromhex(ct_hex)
        plaintext = AESGCM(key).decrypt(iv, ciphertext + tag, None)
        return json.loads(plaintext.decode("utf-8"))
    except (KeyError, TypeError, ValueError, InvalidTag) as exc:
        raise MediaSaveoError(
            ErrorCode.PROCESSING_FAILED,
            "Failed to decrypt DiskWala API payload.",
        ) from exc


def _guess_extension(url: str, filename: str | None = None, content_type: str | None = None) -> str:
    for candidate in (filename or "", urlsplit(url).path):
        lowered = candidate.lower()
        for ext in _EXT_TO_OUTPUT:
            if lowered.endswith(ext):
                return ext
    if content_type:
        mime = content_type.split(";", 1)[0].strip().lower()
        if mime in _MIME_TO_EXT:
            return _MIME_TO_EXT[mime]
    return ".mp4"


def _parse_size_bytes(val: Any) -> int | None:
    if isinstance(val, int) and val > 0:
        return val
    if isinstance(val, str) and val.strip().isdigit():
        parsed = int(val.strip())
        return parsed if parsed > 0 else None
    return None


class DiskWalaProvider(BaseProviderAdapter):
    """Async SSRF-hardened DiskWala resolver using api2.diskwala.net and Mini App auth."""

    provider_id = "diskwala"

    def __init__(
        self,
        *,
        proxy_url: str | None = None,
        api_base_url: str = DEFAULT_DISKWALA_API_BASE_URL,
        session: str | None = None,
        app_id: int = 0,
        api_hash: str | None = None,
        bot_username: str = DEFAULT_DISKWALA_BOT_USERNAME,
        app_short_name: str = DEFAULT_DISKWALA_APP_SHORT_NAME,
        aes_key_hex: str = DEFAULT_DISKWALA_AES_KEY_HEX,
        auth_token: str | None = None,
        cookie: str | None = None,
        allow_non_standard_ports: bool = False,
        max_redirect_hops: int = 5,
        max_file_size_bytes: int = 2_097_152_000,
        request_timeout_seconds: float = 20.0,
        status_timeout_seconds: float = 60.0,
        download_timeout_seconds: float = 900.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._proxy_url = (
            proxy_url.strip() if isinstance(proxy_url, str) and proxy_url.strip() else None
        )
        cleaned_base = api_base_url.strip().rstrip("/") if isinstance(api_base_url, str) else ""
        self._api_base_url = cleaned_base or DEFAULT_DISKWALA_API_BASE_URL
        self._session = session.strip() if isinstance(session, str) and session.strip() else None
        self._app_id = int(app_id) if app_id else 0
        self._api_hash = (
            api_hash.strip() if isinstance(api_hash, str) and api_hash.strip() else None
        )
        self._bot_username = (
            bot_username.strip().lstrip("@")
            if isinstance(bot_username, str) and bot_username.strip()
            else DEFAULT_DISKWALA_BOT_USERNAME
        )
        self._app_short_name = (
            app_short_name.strip()
            if isinstance(app_short_name, str) and app_short_name.strip()
            else DEFAULT_DISKWALA_APP_SHORT_NAME
        )
        self._aes_key_hex = (
            aes_key_hex.strip()
            if isinstance(aes_key_hex, str) and aes_key_hex.strip()
            else DEFAULT_DISKWALA_AES_KEY_HEX
        )
        self._auth_token = (
            auth_token.strip() if isinstance(auth_token, str) and auth_token.strip() else None
        )
        self._cookie = cookie.strip() if isinstance(cookie, str) and cookie.strip() else None
        self._allow_non_standard_ports = allow_non_standard_ports
        self._max_redirect_hops = max_redirect_hops
        self._max_file_size_bytes = max_file_size_bytes
        self._request_timeout_seconds = request_timeout_seconds
        self._status_timeout_seconds = status_timeout_seconds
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

    def _has_telethon_session(self) -> bool:
        return bool(self._session and self._app_id > 0 and self._api_hash)

    def invalidate_cached_token(self) -> None:
        """Evict cached Telethon Mini App token for this provider's session."""
        if not self._session:
            return
        key = _token_cache_key(
            session_str=self._session,
            app_id=self._app_id,
            bot_username=self._bot_username,
            app_short_name=self._app_short_name,
        )
        with _TOKEN_CACHE_LOCK:
            _TOKEN_CACHE.pop(key, None)

    async def _get_auth_token(self, *, force_refresh: bool = False) -> str | None:
        if self._auth_token:
            return self._auth_token
        if not self._has_telethon_session():
            return None

        assert self._session is not None
        assert self._api_hash is not None
        key = _token_cache_key(
            session_str=self._session,
            app_id=self._app_id,
            bot_username=self._bot_username,
            app_short_name=self._app_short_name,
        )
        now = time.monotonic()
        if not force_refresh:
            with _TOKEN_CACHE_LOCK:
                cached = _TOKEN_CACHE.get(key)
                if cached is not None and cached[1] > now:
                    return cached[0]

        token = await asyncio.to_thread(
            _run_telethon_token_sync,
            session_str=self._session,
            app_id=self._app_id,
            api_hash=self._api_hash,
            bot_username=self._bot_username,
            app_short_name=self._app_short_name,
        )
        with _TOKEN_CACHE_LOCK:
            _TOKEN_CACHE[key] = (token, time.monotonic() + _TOKEN_CACHE_TTL_SECONDS)
        return token

    def _build_api_headers(self, token: str | None) -> dict[str, str]:
        headers: dict[str, str] = {
            "X-Bot-Id": "diskwala",
            "Origin": "https://miniapp.diskwala.net",
            "Referer": "https://miniapp.diskwala.net/",
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json, text/plain, */*",
        }
        if token:
            safe_token = token.strip()
            try:
                safe_token.encode("latin-1")
            except UnicodeEncodeError:
                safe_token = quote(safe_token, safe="=&%")
            auth_val = (
                safe_token if safe_token.lower().startswith("bearer ") else f"Bearer {safe_token}"
            )
            try:
                auth_val.encode("latin-1")
            except UnicodeEncodeError as exc:
                raise MediaSaveoError(
                    ErrorCode.SOURCE_UNAVAILABLE,
                    "DiskWala authorization token contains invalid non-ASCII characters.",
                ) from exc
            headers["Authorization"] = auth_val
        if self._cookie:
            try:
                self._cookie.encode("latin-1")
            except UnicodeEncodeError as exc:
                raise MediaSaveoError(
                    ErrorCode.SOURCE_UNAVAILABLE,
                    "DiskWala cookie header contains invalid non-Latin-1 characters.",
                ) from exc
            headers["Cookie"] = self._cookie
        return headers

    def _map_api_error(self, msg: str, *, default_code: ErrorCode) -> MediaSaveoError:
        lowered = msg.lower()
        if any(tok in lowered for tok in ("unauth", "token", "login", "forbidden", "expired auth")):
            return MediaSaveoError(
                ErrorCode.ACCESS_RESTRICTED,
                "DiskWala rejected authentication.",
            )
        if any(tok in lowered for tok in ("not found", "invalid link", "deleted", "expired")):
            return MediaSaveoError(
                ErrorCode.NO_MEDIA_FOUND,
                "DiskWala link is invalid or expired.",
                user_message="This DiskWala link is invalid, expired, or has been removed.",
            )
        return MediaSaveoError(default_code, redact_sensitive_text(msg) or "DiskWala API error.")

    async def _validated_api_url(self, path_and_query: str) -> ValidatedTarget:
        full_url = f"{self._api_base_url}{path_and_query}"
        target = await validate_url(
            full_url,
            allow_non_standard_ports=self._allow_non_standard_ports,
        )
        if self._proxy_url is None:
            await verify_pinned_ip(target)
        return target

    async def _post_download1(
        self,
        client: httpx.AsyncClient,
        link: str,
        token: str | None,
    ) -> tuple[int, Any]:
        target = await self._validated_api_url("/download1")
        resp = await client.post(
            target.url,
            json={"link": link},
            headers=self._build_api_headers(token),
        )
        if resp.status_code in {401, 403, 404, 410} or resp.status_code >= 400:
            return resp.status_code, None
        try:
            raw_json = resp.json()
        except ValueError as exc:
            raise MediaSaveoError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "DiskWala download1 returned invalid JSON.",
            ) from exc
        return resp.status_code, _decrypt_diskwala_response(raw_json, aes_key_hex=self._aes_key_hex)

    async def _get_status1_once(
        self,
        client: httpx.AsyncClient,
        encoded_link: str,
        token: str | None,
    ) -> tuple[int, Any]:
        target = await self._validated_api_url(f"/status1?link={encoded_link}")
        resp = await client.get(
            target.url,
            headers=self._build_api_headers(token),
        )
        if resp.status_code >= 400:
            return resp.status_code, None
        try:
            raw_json = resp.json()
        except ValueError as exc:
            raise MediaSaveoError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "DiskWala status1 returned invalid JSON.",
            ) from exc
        return resp.status_code, _decrypt_diskwala_response(raw_json, aes_key_hex=self._aes_key_hex)

    async def discover(self, url: str, *, max_items: int = 25) -> DiscoveryResult:
        _ = max_items
        if not is_diskwala_url(url):
            raise MediaSaveoError(ErrorCode.INVALID_URL, "Not a supported DiskWala URL.")

        if not self._has_telethon_session() and not self._auth_token and not self._cookie:
            missing_auth_msg = (
                "This DiskWala file requires a configured DiskWala user session or "
                "authenticated token."
            )
            raise MediaSaveoError(
                ErrorCode.ACCESS_RESTRICTED,
                missing_auth_msg,
                user_message=missing_auth_msg,
            )

        try:
            norm = normalize_url(url)
            client = self._acquire_client()
            token = await self._get_auth_token()

            # 1. POST /download1 (invalidate & retry once on 401/403 when Telethon session is used)
            status_code, init_data = await self._post_download1(client, norm.normalized_url, token)
            if status_code in {401, 403} and self._has_telethon_session():
                self.invalidate_cached_token()
                token = await self._get_auth_token(force_refresh=True)
                status_code, init_data = await self._post_download1(
                    client, norm.normalized_url, token
                )

            if status_code in {401, 403}:
                raise MediaSaveoError(
                    ErrorCode.ACCESS_RESTRICTED,
                    f"DiskWala download1 returned HTTP {status_code}.",
                )
            if status_code in {404, 410}:
                raise MediaSaveoError(
                    ErrorCode.NO_MEDIA_FOUND,
                    f"DiskWala link not found (HTTP {status_code}).",
                    user_message="This DiskWala link is invalid, expired, or has been removed.",
                )
            if status_code >= 400:
                raise MediaSaveoError(
                    ErrorCode.SOURCE_UNAVAILABLE,
                    f"DiskWala download1 returned HTTP {status_code}.",
                )
            if isinstance(init_data, dict) and init_data.get("ok") is False:
                err_msg = str(init_data.get("error") or init_data.get("message") or "")
                raise self._map_api_error(err_msg, default_code=ErrorCode.SOURCE_UNAVAILABLE)

            # 2. Poll GET /status1?link=... with adaptive backoff
            encoded_link = quote(norm.normalized_url, safe="")
            deadline = time.monotonic() + self._status_timeout_seconds
            poll_delay = 0.5
            resolved_payload: dict[str, Any] | None = None

            while True:
                st_code, st_data = await self._get_status1_once(client, encoded_link, token)
                if st_code in {401, 403} and self._has_telethon_session():
                    self.invalidate_cached_token()
                    token = await self._get_auth_token(force_refresh=True)
                    st_code, st_data = await self._get_status1_once(client, encoded_link, token)

                if st_code in {401, 403}:
                    raise MediaSaveoError(
                        ErrorCode.ACCESS_RESTRICTED,
                        f"DiskWala status1 returned HTTP {st_code}.",
                    )
                if st_code in {404, 410}:
                    raise MediaSaveoError(
                        ErrorCode.NO_MEDIA_FOUND,
                        f"DiskWala status1 returned HTTP {st_code}.",
                        user_message="This DiskWala link is invalid, expired, or has been removed.",
                    )
                if st_code >= 400:
                    raise MediaSaveoError(
                        ErrorCode.SOURCE_UNAVAILABLE,
                        f"DiskWala status1 returned HTTP {st_code}.",
                    )

                if isinstance(st_data, dict):
                    if isinstance(st_data.get("file"), dict):
                        st_data = {
                            **st_data,
                            "file": _decrypt_diskwala_response(
                                st_data["file"], aes_key_hex=self._aes_key_hex
                            ),
                        }
                    if isinstance(st_data.get("data"), dict):
                        decrypted_data = _decrypt_diskwala_response(
                            st_data["data"], aes_key_hex=self._aes_key_hex
                        )
                        if isinstance(decrypted_data, dict) and isinstance(
                            decrypted_data.get("file"), dict
                        ):
                            decrypted_data = {
                                **decrypted_data,
                                "file": _decrypt_diskwala_response(
                                    decrypted_data["file"], aes_key_hex=self._aes_key_hex
                                ),
                            }
                        st_data = {**st_data, "data": decrypted_data}
                    state = str(st_data.get("status") or "").strip().lower()
                    if state == "error" or st_data.get("ok") is False:
                        err_msg = str(st_data.get("error") or st_data.get("message") or "")
                        raise self._map_api_error(err_msg, default_code=ErrorCode.NO_MEDIA_FOUND)
                    if state == "done":
                        resolved_payload = st_data
                        break

                if time.monotonic() >= deadline:
                    raise MediaSaveoError(
                        ErrorCode.JOB_TIMEOUT,
                        "DiskWala status1 polling timed out.",
                    )
                await asyncio.sleep(poll_delay)
                poll_delay = min(2.0, poll_delay * 1.5)

        except MediaSaveoError:
            raise
        except SSRFError as exc:
            code = (
                ErrorCode.INVALID_URL
                if exc.reason_code in {"INVALID_URL", "INVALID_SCHEME"}
                else ErrorCode.UNSAFE_DESTINATION
            )
            raise MediaSaveoError(code, str(exc)) from exc
        except UnicodeEncodeError as exc:
            raise MediaSaveoError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "DiskWala request headers contain invalid non-ASCII characters.",
            ) from exc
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

        root_obj: dict[str, Any] = resolved_payload if isinstance(resolved_payload, dict) else {}
        raw_data = root_obj.get("data")
        data_obj: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        raw_file = root_obj.get("file")
        raw_data_file = data_obj.get("file")
        file_obj: dict[str, Any] = (
            raw_file
            if isinstance(raw_file, dict)
            else raw_data_file
            if isinstance(raw_data_file, dict)
            else data_obj
            if data_obj
            else root_obj
        )

        download_url: str | None = None
        for container in (file_obj, data_obj, root_obj):
            if not isinstance(container, dict):
                continue
            for key in (
                "downloadUrl",
                "download_url",
                "downloadLink",
                "download_link",
                "streamUrl",
                "stream_url",
                "url",
                "link",
                "dlink",
            ):
                cand = container.get(key)
                if isinstance(cand, str) and cand.strip().startswith(("http://", "https://")):
                    download_url = cand.strip()
                    break
            if download_url is not None:
                break

        if not download_url:
            raise MediaSaveoError(
                ErrorCode.NO_MEDIA_FOUND,
                "DiskWala status1 completed without a download URL.",
            )

        try:
            validated_media = await validate_url(
                download_url,
                allow_non_standard_ports=self._allow_non_standard_ports,
            )
        except SSRFError as exc:
            raise MediaSaveoError(ErrorCode.UNSAFE_DESTINATION, str(exc)) from exc

        size_bytes = _parse_size_bytes(
            file_obj.get("size")
            or file_obj.get("fileSize")
            or data_obj.get("size")
            or data_obj.get("fileSize")
            or root_obj.get("size")
            or root_obj.get("fileSize")
        )
        if size_bytes is not None and size_bytes > self._max_file_size_bytes:
            raise MediaSaveoError(
                ErrorCode.FILE_TOO_LARGE,
                f"DiskWala file size {size_bytes} exceeds limit.",
            )

        raw_name = (
            file_obj.get("name")
            or file_obj.get("fileName")
            or file_obj.get("filename")
            or file_obj.get("title")
            or data_obj.get("name")
            or data_obj.get("fileName")
            or root_obj.get("filename")
            or root_obj.get("name")
        )
        file_id = extract_diskwala_id(norm.normalized_url)
        clean_title = (
            str(raw_name).strip()[:512]
            if isinstance(raw_name, str) and raw_name.strip()
            else f"DiskWala {file_id or 'Video'}"
        )
        ext = _guess_extension(validated_media.url, filename=clean_title)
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
            source_id=file_id,
            title=clean_title,
            source_url=norm.normalized_url,
            webpage_url=norm.normalized_url,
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
                headers: dict[str, str] = {
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://miniapp.diskwala.net/",
                }
                if self._cookie:
                    headers["Cookie"] = self._cookie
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
