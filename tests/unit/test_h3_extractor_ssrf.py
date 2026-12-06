"""Regression tests for H3: yt-dlp and gallery-dl SSRF enforcement and egress proxy."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yt_dlp  # type: ignore[import-untyped]

from core.contracts.media import MediaFormat, OutputKind, ProcessingRequest
from core.providers.gallery_adapter import GalleryDlAdapter
from core.providers.ytdlp_adapter import YtDlpAdapter, _SSRFGuardedYoutubeDL
from core.security.egress_proxy import SSRFEgressProxy


@pytest.mark.asyncio
async def test_egress_proxy_blocks_redirect_and_manifest_to_localhost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_hits: list[str] = []
    public_hits: list[str] = []

    async def _handle_secret(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        raw = await reader.read(4096)
        secret_hits.append(raw.decode("latin1"))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nSECRET")
        await writer.drain()
        writer.close()

    secret_srv = await asyncio.start_server(_handle_secret, "127.0.0.1", 0)
    secret_port = int(secret_srv.sockets[0].getsockname()[1])

    async def _handle_public(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        raw = await reader.read(4096)
        req_line = raw.decode("latin1").split("\r\n", 1)[0]
        public_hits.append(req_line)
        if "/redirect" in req_line:
            body = b""
            resp = (
                f"HTTP/1.1 302 Found\r\n"
                f"Location: http://127.0.0.1:{secret_port}/secret\r\n"
                f"Content-Length: 0\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
        elif "/manifest.m3u8" in req_line:
            body = (
                f"#EXTM3U\n#EXTINF:5.0,\nhttp://127.0.0.1:{secret_port}/seg0.ts\n"
            ).encode()
            resp = (
                f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            ).encode("ascii") + body
        else:
            body = b"PUBLIC_MEDIA"
            resp = (
                f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            ).encode("ascii") + body
        writer.write(resp)
        await writer.drain()
        writer.close()

    public_srv = await asyncio.start_server(_handle_public, "127.0.0.1", 0)
    public_port = int(public_srv.sockets[0].getsockname()[1])

    real_open_conn = asyncio.open_connection

    async def _routed_open_connection(host: str, port: int, **kwargs):  # type: ignore[no-untyped-def]
        if host == "93.184.216.34" and port == public_port:
            return await real_open_conn("127.0.0.1", public_port, **kwargs)
        return await real_open_conn(host, port, **kwargs)

    monkeypatch.setattr(
        "core.security.egress_proxy.asyncio.open_connection", _routed_open_connection
    )

    async def _fake_resolver(hostname: str, port: int) -> list[str]:
        _ = port
        if hostname == "public.example.com":
            return ["93.184.216.34"]
        return ["127.0.0.1"]

    proxy = SSRFEgressProxy(allow_non_standard_ports=True, resolver=_fake_resolver)
    try:
        async with (
            proxy as proxy_url,
            httpx.AsyncClient(
                proxy=proxy_url,
                follow_redirects=True,
                trust_env=False,
            ) as client,
        ):
            # 1. Normal public download succeeds and pins to 93.184.216.34
            ok_resp = await client.get(f"http://public.example.com:{public_port}/ok.mp4")
            assert ok_resp.status_code == 200
            assert ok_resp.content == b"PUBLIC_MEDIA"
            assert ("93.184.216.34", public_port) in proxy.allowed_targets

            # 2. Public URL redirecting to localhost is blocked by proxy (403)
            redir_resp = await client.get(
                f"http://public.example.com:{public_port}/redirect"
            )
            assert redir_resp.status_code == 403
            assert b"SSRF blocked" in redir_resp.content

            # 3. Manifest referencing localhost segment is blocked when fetched
            m_resp = await client.get(
                f"http://public.example.com:{public_port}/manifest.m3u8"
            )
            assert m_resp.status_code == 200
            seg_url = next(
                line for line in m_resp.text.splitlines() if line.startswith("http")
            )
            seg_resp = await client.get(seg_url)
            assert seg_resp.status_code == 403

        assert secret_hits == []
        assert len(proxy.blocked_targets) >= 2
    finally:
        secret_srv.close()
        public_srv.close()
        await secret_srv.wait_closed()
        await public_srv.wait_closed()


def test_ssrf_guarded_ytdlp_urlopen_blocks_private_destinations() -> None:
    with _SSRFGuardedYoutubeDL({"quiet": True}, allow_non_standard_ports=True) as ydl:
        for unsafe_url in (
            "http://127.0.0.1:8080/secret.mp4",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/manifest.m3u8",
            "http://[::1]:8000/video.mp4",
        ):
            with pytest.raises(yt_dlp.utils.DownloadError, match="SSRF blocked"):
                ydl.urlopen(unsafe_url)


@pytest.mark.asyncio
async def test_ytdlp_preserves_operator_youtube_proxy_while_guarding_urls() -> None:
    adapter = YtDlpAdapter(operator_youtube_proxy_url="socks5://127.0.0.1:40000")
    yt_opts = adapter._base_ydl_opts(target_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert yt_opts["proxy"] == "socks5://127.0.0.1:40000"

    non_yt_opts = adapter._base_ydl_opts(target_url="https://vimeo.com/123456")
    assert "proxy" not in non_yt_opts

    # Even when operator YouTube proxy is configured, _SSRFGuardedYoutubeDL blocks private URLs
    with (
        _SSRFGuardedYoutubeDL(yt_opts) as ydl,
        pytest.raises(yt_dlp.utils.DownloadError, match="SSRF blocked"),
    ):
        ydl.urlopen("http://127.0.0.1/private")


@pytest.mark.asyncio
async def test_gallery_dl_routes_through_egress_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "core.providers.gallery_adapter.validate_url",
        AsyncMock(),
    )
    seen_cmds: list[list[str]] = []

    async def _fake_runner(cmd: list[str], _timeout: int) -> tuple[int, bytes, bytes]:
        seen_cmds.append(cmd)
        if "--dump-json" in cmd:
            return 0, b'[[3, "https://cdn.example.com/1.jpg", {"title": "pic"}]]', b""
        (tmp_path / "1.jpg").write_bytes(b"img")
        return 0, b"", b""

    adapter = GalleryDlAdapter(runner=_fake_runner)
    disc = await adapter.discover("https://example.com/post/1")
    assert disc.total_available_count == 1
    assert "--proxy" in seen_cmds[0]
    proxy_idx = seen_cmds[0].index("--proxy")
    assert seen_cmds[0][proxy_idx + 1].startswith("http://127.0.0.1:")

    req = ProcessingRequest(
        job_id="j1",
        user_id=1,
        source_url="https://example.com/post/1",
        provider_id="gallery_dl",
        selected_format=MediaFormat(
            format_id="best",
            format_signature="best",
            label="Best",
            ext="jpg",
            output_kind=OutputKind.IMAGE,
        ),
    )
    out = await adapter.download(req, tmp_path)
    assert out.exists()
    assert "--proxy" in seen_cmds[1]
