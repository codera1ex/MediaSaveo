"""Unit tests for DiskWalaProvider (direct resolver, AES-256-GCM, Telethon auth, SSRF)."""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.config import Settings
from core.contracts.media import (
    DiscoveryCountKind,
    MediaFormat,
    OutputKind,
    ProcessingRequest,
)
from core.errors.taxonomy import ErrorCode, MediaSaveoError
from core.providers.compatibility_registry import CompatibilityRegistry
from core.providers.direct_media_adapter import DirectMediaAdapter
from core.providers.diskwala_provider import (
    DEFAULT_DISKWALA_AES_KEY_HEX,
    DiskWalaProvider,
    _decrypt_diskwala_response,
    _extract_webapp_init_data,
    clear_diskwala_token_cache,
    extract_diskwala_id,
    is_diskwala_url,
)
from core.providers.registry import ProviderRegistry
from core.security.ssrf import ValidatedTarget


def _encrypt_diskwala_payload(payload: dict[str, object], key_hex: str) -> dict[str, object]:
    iv = os.urandom(12)
    pt = json.dumps(payload).encode("utf-8")
    ct_and_tag = AESGCM(bytes.fromhex(key_hex)).encrypt(iv, pt, None)
    ct, tag = ct_and_tag[:-16], ct_and_tag[-16:]
    return {
        "_x": True,
        "s": iv.hex(),
        "h": tag.hex(),
        "p": ct.hex(),
    }


def test_is_diskwala_url_and_id_extraction_rejects_open_redirects() -> None:
    hex24 = "65a1b2c3d4e5f60718293a4b"
    assert is_diskwala_url(f"https://diskwala.com/app/{hex24}") is True
    assert is_diskwala_url(f"https://www.diskwala.in/sharing/link/{hex24}") is True
    assert is_diskwala_url(f"https://diskwala.net/share/{hex24}") is True
    assert is_diskwala_url("https://diskwala.org/d/abc123") is True
    assert is_diskwala_url("https://diskwala.co/view/clip99") is True
    assert is_diskwala_url("https://diskwala.com/v/vid1") is True
    assert is_diskwala_url("https://diskwala.com/f/file1") is True
    assert is_diskwala_url("https://dwlink.in/s/item42") is True
    assert is_diskwala_url("https://miniapp.diskwala.net/") is True
    assert is_diskwala_url(f"https://t.me/sky577bot/open?startapp={hex24}") is True
    assert is_diskwala_url("https://t.me/sky577bot?start=ref_xyz") is True

    # Reject open-redirect bypasses, lookalike suffixes, userinfo, and plain t.me posts
    assert is_diskwala_url("https://evil.com/?next=https://diskwala.com/app/abc123") is False
    assert is_diskwala_url("https://diskwala.com.evil.com/app/abc123") is False
    assert is_diskwala_url("https://user:pass@diskwala.com/app/abc123") is False
    assert is_diskwala_url("ftp://diskwala.com/app/abc123") is False
    assert is_diskwala_url("https://t.me/somechannel/123") is False
    assert is_diskwala_url("https://youtube.com/watch?v=abc") is False

    assert extract_diskwala_id(f"https://diskwala.com/app/{hex24}") == hex24
    assert extract_diskwala_id(f"https://t.me/sky577bot/open?startapp=app_{hex24}") == hex24
    assert extract_diskwala_id("https://dwlink.in/s/item42") == "item42"
    assert extract_diskwala_id("https://diskwala.com/?file_id=f999") == "f999"


def test_compatibility_registry_and_settings_defaults() -> None:
    compat = CompatibilityRegistry.load_from_manifests()
    entry = compat.match_url("https://www.diskwala.com/app/abc123")
    assert entry is not None
    assert entry.provider_id == "diskwala"
    assert entry.display_name == "DiskWala"
    assert compat.match_url("https://miniapp.diskwala.net/") is not None

    ytdlp_stub = MagicMock()
    ytdlp_stub.provider_id = "ytdlp"
    ytdlp_stub.can_handle.return_value = True

    provider = DiskWalaProvider()
    reg = ProviderRegistry([DirectMediaAdapter(), provider, ytdlp_stub])
    assert reg.resolve("https://diskwala.com/app/abc123") is provider
    assert reg.resolve("https://youtube.com/watch?v=abc") is ytdlp_stub

    s = Settings(
        bot_token="123456:ABCDEF",  # type: ignore[arg-type]
        operator_diskwala_api_base_url=" https://api2.diskwala.net/api/diskwala/ ",
        operator_diskwala_app_id="",  # type: ignore[arg-type]
        operator_diskwala_session="   ",
        operator_diskwala_api_hash=" ",
        operator_diskwala_bot_username=" ",
        operator_diskwala_app_short_name=" ",
        operator_diskwala_aes_key_hex=" ",
    )
    assert s.operator_diskwala_api_base_url == "https://api2.diskwala.net/api/diskwala"
    assert s.operator_diskwala_app_id == 0
    assert s.operator_diskwala_session is None
    assert s.operator_diskwala_api_hash is None
    assert s.operator_diskwala_bot_username == "sky577bot"
    assert s.operator_diskwala_app_short_name == "open"
    assert s.operator_diskwala_aes_key_hex == DEFAULT_DISKWALA_AES_KEY_HEX


def test_aes_256_gcm_decrypt_diskwala_response() -> None:
    plain = {"ok": True, "status": "done", "downloadUrl": "https://cdn.diskwala.net/v.mp4"}
    encrypted = _encrypt_diskwala_payload(plain, DEFAULT_DISKWALA_AES_KEY_HEX)
    assert _decrypt_diskwala_response(encrypted, aes_key_hex=DEFAULT_DISKWALA_AES_KEY_HEX) == plain
    assert _decrypt_diskwala_response(plain, aes_key_hex=DEFAULT_DISKWALA_AES_KEY_HEX) == plain

    tampered = dict(encrypted)
    tampered["h"] = "00" * 16
    with pytest.raises(MediaSaveoError) as err:
        _decrypt_diskwala_response(tampered, aes_key_hex=DEFAULT_DISKWALA_AES_KEY_HEX)
    assert err.value.code == ErrorCode.PROCESSING_FAILED


@pytest.mark.asyncio
async def test_missing_session_or_auth_raises_access_restricted() -> None:
    provider = DiskWalaProvider()
    with pytest.raises(MediaSaveoError) as exc_info:
        await provider.discover("https://diskwala.com/app/65a1b2c3d4e5f60718293a4b")
    assert exc_info.value.code == ErrorCode.ACCESS_RESTRICTED
    assert "user session or authenticated token" in exc_info.value.user_message


@pytest.mark.asyncio
async def test_token_caching_and_401_invalidation_retry_plus_status_polling(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clear_diskwala_token_cache()

    async def _fake_validate(url: str, **_kwargs: object) -> ValidatedTarget:
        return ValidatedTarget(
            url=url,
            scheme="https",
            hostname="api2.diskwala.net",
            port=443,
            resolved_ips=("93.184.216.34",),
            pinned_ip="93.184.216.34",
        )

    monkeypatch.setattr("core.providers.diskwala_provider.validate_url", _fake_validate)
    monkeypatch.setattr("core.providers.diskwala_provider.verify_pinned_ip", AsyncMock())
    monkeypatch.setattr("core.providers.diskwala_provider.asyncio.sleep", AsyncMock())

    token_calls = 0

    def _fake_telethon_sync(**_kwargs: object) -> str:
        nonlocal token_calls
        token_calls += 1
        return f"secret_miniapp_tok_{token_calls}"

    monkeypatch.setattr(
        "core.providers.diskwala_provider._run_telethon_token_sync",
        _fake_telethon_sync,
    )

    seen_auth_headers: list[str] = []
    post_attempts = 0
    status_polls = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_attempts, status_polls
        seen_auth_headers.append(request.headers.get("authorization", ""))
        assert request.headers.get("x-bot-id") == "diskwala"
        assert request.headers.get("origin") == "https://miniapp.diskwala.net"

        if request.method == "POST" and request.url.path.endswith("/download1"):
            post_attempts += 1
            if post_attempts == 1:
                return httpx.Response(401, json={"ok": False, "error": "expired"})
            return httpx.Response(
                200,
                json=_encrypt_diskwala_payload({"ok": True}, DEFAULT_DISKWALA_AES_KEY_HEX),
            )

        if request.method == "GET" and request.url.path.endswith("/status1"):
            status_polls += 1
            if status_polls == 1:
                return httpx.Response(
                    200,
                    json=_encrypt_diskwala_payload(
                        {"status": "pending"}, DEFAULT_DISKWALA_AES_KEY_HEX
                    ),
                )
            inner_file = _encrypt_diskwala_payload(
                {
                    "name": "Resolved_Movie.mp4",
                    "size": 12_345_678,
                    "downloadUrl": "https://cdn.diskwala.net/files/resolved.mp4",
                },
                DEFAULT_DISKWALA_AES_KEY_HEX,
            )
            return httpx.Response(
                200,
                json={"status": "done", "file": inner_file},
            )

        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        provider = DiskWalaProvider(
            http_client=client,
            session="secret_string_session_xyz",
            app_id=12345,
            api_hash="secret_api_hash_abc",
            cookie="secret_cookie_val",
        )
        res = await provider.discover("https://diskwala.com/app/65a1b2c3d4e5f60718293a4b")
        assert res.provider_id == "diskwala"
        assert res.count_kind == DiscoveryCountKind.SINGLE
        assert res.items[0].title == "Resolved_Movie.mp4"
        assert res.items[0].formats[0].filesize_bytes == 12_345_678
        assert res.items[0].formats[0].direct_url == "https://cdn.diskwala.net/files/resolved.mp4"

        assert token_calls == 2  # initial + 1 refresh after 401
        assert post_attempts == 2
        assert status_polls == 2
        assert seen_auth_headers[0] == "Bearer secret_miniapp_tok_1"
        assert seen_auth_headers[1] == "Bearer secret_miniapp_tok_2"

        # Second call reuses cached token_2 without re-running Telethon
        status_polls = 0
        await provider.discover("https://diskwala.com/app/65a1b2c3d4e5f60718293a4b")
        assert token_calls == 2

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    for secret in (
        "secret_string_session_xyz",
        "secret_api_hash_abc",
        "secret_miniapp_tok_1",
        "secret_miniapp_tok_2",
        "secret_cookie_val",
        DEFAULT_DISKWALA_AES_KEY_HEX,
    ):
        assert secret not in combined


@pytest.mark.asyncio
async def test_status_error_timeout_and_ssrf_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_validate(url: str, **_kwargs: object) -> ValidatedTarget:
        if "127.0.0.1" in url or "169.254.169.254" in url:
            from core.security.ssrf import SSRFError

            raise SSRFError("BLOCKED_IP", "Access to non-public IP is blocked.")
        return ValidatedTarget(
            url=url,
            scheme="https",
            hostname="api2.diskwala.net",
            port=443,
            resolved_ips=("93.184.216.34",),
            pinned_ip="93.184.216.34",
        )

    monkeypatch.setattr("core.providers.diskwala_provider.validate_url", _fake_validate)
    monkeypatch.setattr("core.providers.diskwala_provider.verify_pinned_ip", AsyncMock())
    monkeypatch.setattr("core.providers.diskwala_provider.asyncio.sleep", AsyncMock())

    # 1. status == "error" -> NO_MEDIA_FOUND
    client = MagicMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=httpx.Response(200, json={"ok": True}))
    client.get = AsyncMock(
        return_value=httpx.Response(
            200,
            json={"status": "error", "error": "File not found or deleted"},
        )
    )
    provider = DiskWalaProvider(
        http_client=client,
        auth_token="tok_static",
        status_timeout_seconds=0.05,
    )
    with pytest.raises(MediaSaveoError) as err_nf:
        await provider.discover("https://diskwala.com/app/65a1b2c3d4e5f60718293a4b")
    assert err_nf.value.code == ErrorCode.NO_MEDIA_FOUND

    # 2. status polling timeout -> JOB_TIMEOUT
    client.get = AsyncMock(return_value=httpx.Response(200, json={"status": "pending"}))
    with pytest.raises(MediaSaveoError) as err_to:
        await provider.discover("https://diskwala.com/app/65a1b2c3d4e5f60718293a4b")
    assert err_to.value.code == ErrorCode.JOB_TIMEOUT

    # 3. SSRF unsafe download URL returned by status -> UNSAFE_DESTINATION
    client.get = AsyncMock(
        return_value=httpx.Response(
            200,
            json={
                "status": "done",
                "file": {
                    "name": "evil.mp4",
                    "downloadUrl": "http://127.0.0.1/internal.mp4",
                },
            },
        )
    )
    with pytest.raises(MediaSaveoError) as err_ssrf:
        await provider.discover("https://diskwala.com/app/65a1b2c3d4e5f60718293a4b")
    assert err_ssrf.value.code == ErrorCode.UNSAFE_DESTINATION


@pytest.mark.asyncio
async def test_diskwala_streaming_download_progress_and_part_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_validate(url: str, **_kwargs: object) -> ValidatedTarget:
        return ValidatedTarget(
            url=url,
            scheme="https",
            hostname="cdn.diskwala.net",
            port=443,
            resolved_ips=("93.184.216.34",),
            pinned_ip="93.184.216.34",
        )

    monkeypatch.setattr("core.providers.diskwala_provider.validate_url", _fake_validate)
    monkeypatch.setattr("core.providers.diskwala_provider.verify_pinned_ip", AsyncMock())

    async def _stream_handler(request: httpx.Request) -> httpx.Response:
        if "fail" in str(request.url):
            return httpx.Response(502, text="Bad Gateway")
        if "oversize" in str(request.url):
            return httpx.Response(
                200,
                headers={"content-length": "999999999"},
                content=b"0" * 1024,
            )
        return httpx.Response(
            200,
            headers={"content-length": "10"},
            content=b"hello12345",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_stream_handler)) as client:
        provider = DiskWalaProvider(http_client=client, max_file_size_bytes=5000)
        progress_updates: list[tuple[int, int | None]] = []

        async def _on_progress(done: int, total: int | None) -> None:
            progress_updates.append((done, total))

        fmt = MediaFormat(
            format_id="diskwala_best",
            format_signature="diskwala_mp4",
            label="DiskWala MP4",
            ext="mp4",
            output_kind=OutputKind.VIDEO_MP4,
            direct_url="https://cdn.diskwala.net/files/ok.mp4",
        )
        req = ProcessingRequest(
            job_id="dw-job-1",
            provider_id="diskwala",
            source_url="https://diskwala.com/app/65a1b2c3d4e5f60718293a4b",
            selected_format=fmt,
            output_kind=OutputKind.VIDEO_MP4,
            max_file_size_bytes=2_000_000,
        )
        out_path = await provider.download(req, tmp_path, progress_cb=_on_progress)
        assert out_path.exists()
        assert out_path.read_bytes() == b"hello12345"
        assert progress_updates[-1] == (10, 10)
        assert not list(tmp_path.glob(".*.part"))

        # Error cleans partial .part file
        bad_req = req.model_copy(
            update={
                "selected_format": fmt.model_copy(
                    update={"direct_url": "https://cdn.diskwala.net/files/fail.mp4"}
                )
            }
        )
        with pytest.raises(MediaSaveoError) as err_dl:
            await provider.download(bad_req, tmp_path)
        assert err_dl.value.code == ErrorCode.SOURCE_UNAVAILABLE
        assert not list(tmp_path.glob(".*.part"))

        # Oversize rejects cleanly
        big_req = req.model_copy(
            update={
                "selected_format": fmt.model_copy(
                    update={"direct_url": "https://cdn.diskwala.net/files/oversize.mp4"}
                )
            }
        )
        with pytest.raises(MediaSaveoError) as err_size:
            await provider.download(big_req, tmp_path)
        assert err_size.value.code == ErrorCode.FILE_TOO_LARGE
        assert not list(tmp_path.glob(".*.part"))

    proxied = DiskWalaProvider(proxy_url="socks5://user:topsecret@127.0.0.1:40000")
    await proxied.aclose()


@pytest.mark.asyncio
async def test_tgwebappdata_percent_encoding_non_ascii_and_status1_variants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Non-ASCII characters inside tgWebAppData are preserved as percent-encoded ASCII
    webview_url = (
        "https://miniapp.diskwala.net/#tgWebAppData="
        "user%3D%7B%22first_name%22%3A%22Raghav%20%F0%9F%9A%80%22%7D%26auth_date%3D1700000000"
        "&tgWebAppVersion=7.0"
    )
    extracted = _extract_webapp_init_data(webview_url)
    extracted.encode("latin-1")
    assert "=" in extracted and "&" in extracted
    assert "%F0%9F%9A%80" in extracted

    async def _fake_validate(url: str, **_kwargs: object) -> ValidatedTarget:
        return ValidatedTarget(
            url=url,
            scheme="https",
            hostname="api2.diskwala.net",
            port=443,
            resolved_ips=("93.184.216.34",),
            pinned_ip="93.184.216.34",
        )

    monkeypatch.setattr("core.providers.diskwala_provider.validate_url", _fake_validate)
    monkeypatch.setattr("core.providers.diskwala_provider.verify_pinned_ip", AsyncMock())

    # Non-Latin-1 cookie maps to SOURCE_UNAVAILABLE (never INVALID_URL or UnicodeEncodeError)
    client_bad_cookie = MagicMock(spec=httpx.AsyncClient)
    provider_bad_cookie = DiskWalaProvider(
        http_client=client_bad_cookie,
        auth_token="ascii_tok",
        cookie="sess=🚀",
    )
    with pytest.raises(MediaSaveoError) as cookie_err:
        await provider_bad_cookie.discover("https://diskwala.com/app/65a1b2c3d4e5f60718293a4b")
    assert cookie_err.value.code == ErrorCode.SOURCE_UNAVAILABLE

    # status1 with encrypted data wrapper + downloadLink + fileName + fileSize
    enc_data = _encrypt_diskwala_payload(
        {
            "fileName": "Data_Clip.mp4",
            "fileSize": "9876543",
            "downloadLink": "https://cdn.diskwala.net/dl/data_clip.mp4",
        },
        DEFAULT_DISKWALA_AES_KEY_HEX,
    )
    client_data = MagicMock(spec=httpx.AsyncClient)
    client_data.post = AsyncMock(return_value=httpx.Response(200, json={"ok": True}))
    client_data.get = AsyncMock(
        return_value=httpx.Response(200, json={"status": "done", "data": enc_data})
    )
    provider_data = DiskWalaProvider(http_client=client_data, auth_token="ascii_tok")
    res_data = await provider_data.discover("https://diskwala.com/app/65a1b2c3d4e5f60718293a4b")
    assert res_data.items[0].title == "Data_Clip.mp4"
    assert res_data.items[0].formats[0].filesize_bytes == 9_876_543
    assert res_data.items[0].formats[0].direct_url == "https://cdn.diskwala.net/dl/data_clip.mp4"

    # status1 with streamUrl field directly
    client_stream = MagicMock(spec=httpx.AsyncClient)
    client_stream.post = AsyncMock(return_value=httpx.Response(200, json={"ok": True}))
    client_stream.get = AsyncMock(
        return_value=httpx.Response(
            200,
            json={
                "status": "done",
                "file": {
                    "name": "Stream_Audio.mp3",
                    "size": 1_234_567,
                    "streamUrl": "https://cdn.diskwala.net/stream/audio.mp3",
                },
            },
        )
    )
    provider_stream = DiskWalaProvider(http_client=client_stream, auth_token="ascii_tok")
    res_stream = await provider_stream.discover("https://diskwala.com/app/65a1b2c3d4e5f60718293a4b")
    assert res_stream.items[0].title == "Stream_Audio.mp3"
    assert res_stream.items[0].formats[0].output_kind == OutputKind.AUDIO_MP3
    assert res_stream.items[0].formats[0].direct_url == "https://cdn.diskwala.net/stream/audio.mp3"
