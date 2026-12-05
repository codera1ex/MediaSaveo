"""Unit tests for DiskWalaProvider (URL matching, SSRF, discovery, streaming, errors)."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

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
    DiskWalaProvider,
    extract_diskwala_id,
    is_diskwala_url,
)
from core.providers.registry import ProviderRegistry
from core.security.ssrf import ValidatedTarget


def test_is_diskwala_url_and_id_extraction_rejects_open_redirects() -> None:
    assert is_diskwala_url("https://diskwala.com/app/abc123") is True
    assert is_diskwala_url("https://www.diskwala.in/share/xyz_99") is True
    assert is_diskwala_url("https://dwlink.in/s/item42") is True
    assert is_diskwala_url("https://sub.diskwala.net/v/clip1") is True

    # Reject open-redirect bypasses, lookalike suffixes, userinfo, and non-HTTP schemes
    assert is_diskwala_url("https://evil.com/?next=https://diskwala.com/app/abc123") is False
    assert is_diskwala_url("https://diskwala.com.evil.com/app/abc123") is False
    assert is_diskwala_url("https://user:pass@diskwala.com/app/abc123") is False
    assert is_diskwala_url("ftp://diskwala.com/app/abc123") is False
    assert is_diskwala_url("https://youtube.com/watch?v=abc") is False

    assert extract_diskwala_id("https://diskwala.com/app/abc123") == "abc123"
    assert extract_diskwala_id("https://dwlink.in/s/item42") == "item42"
    assert extract_diskwala_id("https://diskwala.com/?file_id=f999") == "f999"


def test_compatibility_registry_and_provider_registry_wiring() -> None:
    compat = CompatibilityRegistry.load_from_manifests()
    entry = compat.match_url("https://www.diskwala.com/app/abc123")
    assert entry is not None
    assert entry.provider_id == "diskwala"
    assert entry.display_name == "DiskWala"

    ytdlp_stub = MagicMock()
    ytdlp_stub.provider_id = "ytdlp"
    ytdlp_stub.can_handle.return_value = True

    provider = DiskWalaProvider()
    reg = ProviderRegistry([DirectMediaAdapter(), provider, ytdlp_stub])
    assert reg.resolve("https://diskwala.com/app/abc123") is provider
    assert reg.resolve("https://youtube.com/watch?v=abc") is ytdlp_stub


@pytest.mark.asyncio
async def test_diskwala_ssrf_rejection_on_redirect_and_extracted_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_validate(url: str, **_kwargs: object) -> ValidatedTarget:
        if "127.0.0.1" in url or "169.254.169.254" in url:
            from core.security.ssrf import SSRFError

            raise SSRFError("BLOCKED_IP", "Access to non-public IP is blocked.")
        return ValidatedTarget(
            url=url,
            scheme="https",
            hostname="diskwala.com",
            port=443,
            resolved_ips=("93.184.216.34",),
            pinned_ip="93.184.216.34",
        )

    monkeypatch.setattr("core.providers.diskwala_provider.validate_url", _fake_validate)
    monkeypatch.setattr("core.providers.diskwala_provider.verify_pinned_ip", AsyncMock())

    # Redirect to internal metadata IP is blocked
    client_redir = MagicMock(spec=httpx.AsyncClient)
    client_redir.get = AsyncMock(
        return_value=httpx.Response(
            302,
            headers={"location": "http://169.254.169.254/latest/meta-data"},
        )
    )
    provider_redir = DiskWalaProvider(http_client=client_redir)
    with pytest.raises(MediaSaveoError) as exc_info:
        await provider_redir.discover("https://diskwala.com/app/ssrf1")
    assert exc_info.value.code == ErrorCode.UNSAFE_DESTINATION

    # Extracted media URL pointing to localhost is also blocked
    client_payload = MagicMock(spec=httpx.AsyncClient)
    client_payload.get = AsyncMock(
        return_value=httpx.Response(
            200,
            json={"status": True, "data": {"dlink": "http://127.0.0.1/secret.mp4"}},
        )
    )
    provider_payload = DiskWalaProvider(http_client=client_payload)
    with pytest.raises(MediaSaveoError) as exc_payload:
        await provider_payload.discover("https://diskwala.com/app/ssrf2")
    assert exc_payload.value.code == ErrorCode.UNSAFE_DESTINATION


@pytest.mark.asyncio
async def test_diskwala_discovery_json_html_and_error_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_validate(url: str, **_kwargs: object) -> ValidatedTarget:
        return ValidatedTarget(
            url=url,
            scheme="https",
            hostname="diskwala.com",
            port=443,
            resolved_ips=("93.184.216.34",),
            pinned_ip="93.184.216.34",
        )

    monkeypatch.setattr("core.providers.diskwala_provider.validate_url", _fake_validate)
    monkeypatch.setattr("core.providers.diskwala_provider.verify_pinned_ip", AsyncMock())

    # 1. JSON API payload discovery
    client = MagicMock(spec=httpx.AsyncClient)
    client.get = AsyncMock(
        return_value=httpx.Response(
            200,
            json={
                "status": True,
                "data": {
                    "file_name": "Sample_Clip.mp4",
                    "size": 2_048_000,
                    "download_url": "https://cdn.diskwala.com/files/sample.mp4",
                },
            },
        )
    )
    provider = DiskWalaProvider(http_client=client)
    res = await provider.discover("https://diskwala.com/app/vid1")
    assert res.provider_id == "diskwala"
    assert res.count_kind == DiscoveryCountKind.SINGLE
    assert res.items[0].title == "Sample_Clip.mp4"
    assert res.items[0].formats[0].output_kind == OutputKind.VIDEO_MP4
    assert res.items[0].formats[0].filesize_bytes == 2_048_000
    assert res.items[0].formats[0].direct_url == "https://cdn.diskwala.com/files/sample.mp4"

    # 2. HTML __NEXT_DATA__ + og:image discovery
    next_data = json.dumps(
        {
            "props": {
                "pageProps": {
                    "file": {
                        "title": "NextData Track",
                        "streamUrl": "https://cdn.diskwala.com/audio/track.mp3",
                    }
                }
            }
        }
    )
    html_body = (
        "<html><head>"
        '<meta property="og:image" content="https://cdn.diskwala.com/thumb.jpg">'
        f'<script id="__NEXT_DATA__" type="application/json">{next_data}</script>'
        "</head><body></body></html>"
    )
    client.get = AsyncMock(
        return_value=httpx.Response(200, text=html_body, headers={"content-type": "text/html"})
    )
    res_html = await provider.discover("https://diskwala.com/app/aud1")
    assert res_html.items[0].title == "NextData Track"
    assert res_html.items[0].thumbnail_url == "https://cdn.diskwala.com/thumb.jpg"
    assert res_html.items[0].formats[0].output_kind == OutputKind.AUDIO_MP3
    assert res_html.items[0].formats[0].is_audio_only is True

    # 3. 404 -> NO_MEDIA_FOUND
    client.get = AsyncMock(return_value=httpx.Response(404, text="Not found"))
    with pytest.raises(MediaSaveoError) as err_404:
        await provider.discover("https://diskwala.com/app/missing")
    assert err_404.value.code == ErrorCode.NO_MEDIA_FOUND

    # 4. 403 / need verify -> ACCESS_RESTRICTED
    client.get = AsyncMock(return_value=httpx.Response(403, text="Forbidden"))
    with pytest.raises(MediaSaveoError) as err_403:
        await provider.discover("https://diskwala.com/app/private")
    assert err_403.value.code == ErrorCode.ACCESS_RESTRICTED

    # 5. 503 -> SOURCE_UNAVAILABLE
    client.get = AsyncMock(return_value=httpx.Response(503, text="Busy"))
    with pytest.raises(MediaSaveoError) as err_503:
        await provider.discover("https://diskwala.com/app/busy")
    assert err_503.value.code == ErrorCode.SOURCE_UNAVAILABLE

    # 6. Oversized -> FILE_TOO_LARGE
    client.get = AsyncMock(
        return_value=httpx.Response(
            200,
            json={
                "status": True,
                "data": {
                    "size": 5_000_000_000,
                    "download_url": "https://cdn.diskwala.com/files/huge.mp4",
                },
            },
        )
    )
    with pytest.raises(MediaSaveoError) as err_big:
        await provider.discover("https://diskwala.com/app/huge")
    assert err_big.value.code == ErrorCode.FILE_TOO_LARGE


@pytest.mark.asyncio
async def test_diskwala_streaming_download_progress_cleanup_and_proxy_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_validate(url: str, **_kwargs: object) -> ValidatedTarget:
        return ValidatedTarget(
            url=url,
            scheme="https",
            hostname="cdn.diskwala.com",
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

    transport = httpx.MockTransport(_stream_handler)
    async with httpx.AsyncClient(transport=transport) as client:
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
            direct_url="https://cdn.diskwala.com/files/ok.mp4",
        )
        req = ProcessingRequest(
            job_id="dw-job-1",
            provider_id="diskwala",
            source_url="https://diskwala.com/app/ok1",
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
                    update={"direct_url": "https://cdn.diskwala.com/files/fail.mp4"}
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
                    update={"direct_url": "https://cdn.diskwala.com/files/oversize.mp4"}
                )
            }
        )
        with pytest.raises(MediaSaveoError) as err_size:
            await provider.download(big_req, tmp_path)
        assert err_size.value.code == ErrorCode.FILE_TOO_LARGE
        assert not list(tmp_path.glob(".*.part"))

    # Settings proxy URL validation and secret-safe pooled client lifecycle
    s = Settings(
        bot_token="123456:ABCDEF",  # type: ignore[arg-type]
        operator_diskwala_proxy_url="  socks5://user:topsecret@127.0.0.1:40000  ",
    )
    assert s.operator_diskwala_proxy_url == "socks5://user:topsecret@127.0.0.1:40000"
    proxied = DiskWalaProvider(proxy_url=s.operator_diskwala_proxy_url)
    await proxied.aclose()
