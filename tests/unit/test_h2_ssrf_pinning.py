"""Regression tests for H2: Connection-level SSRF DNS pinning and operator proxy allowlisting."""

from unittest.mock import AsyncMock, MagicMock

import httpcore
import httpx
import pytest

from core.errors.taxonomy import ErrorCode, MediaSaveoError
from core.providers.direct_media_adapter import DirectMediaAdapter
from core.security.ssrf import (
    SSRFError,
    SSRFValidatingNetworkBackend,
    create_ssrf_safe_http_client,
    validate_proxy_url,
    validate_url,
    verify_pinned_ip,
)


@pytest.mark.asyncio
async def test_backend_pins_public_ip_and_preserves_host_header() -> None:
    connected_targets: list[tuple[str, int]] = []
    sent_requests: list[bytes] = []

    class _FakeStream(httpcore.AsyncNetworkStream):
        def __init__(self) -> None:
            self._chunks = [
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
            ]

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            _ = (max_bytes, timeout)
            return self._chunks.pop(0) if self._chunks else b""

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            _ = timeout
            sent_requests.append(buffer)

        async def aclose(self) -> None:
            return None

        async def start_tls(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            _ = (args, kwargs)
            return self

        def get_extra_info(self, info: str):  # type: ignore[no-untyped-def]
            _ = info
            return None

    inner = MagicMock(spec=httpcore.AsyncNetworkBackend)

    async def _fake_connect_tcp(
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,  # type: ignore[no-untyped-def]
    ) -> httpcore.AsyncNetworkStream:
        _ = (timeout, local_address, socket_options)
        connected_targets.append((host, port))
        return _FakeStream()

    inner.connect_tcp = AsyncMock(side_effect=_fake_connect_tcp)

    async def _pub_resolver(hostname: str, port: int) -> list[str]:
        _ = (hostname, port)
        return ["93.184.216.34"]

    transport = httpx.AsyncHTTPTransport(trust_env=False)
    transport._pool._network_backend = SSRFValidatingNetworkBackend(  # type: ignore[attr-defined]
        inner=inner,
        resolver=_pub_resolver,
    )
    async with httpx.AsyncClient(
        transport=transport, follow_redirects=False, trust_env=False
    ) as client:
        resp = await client.get("http://cdn.example.com/video.mp4")

    assert resp.status_code == 200
    assert connected_targets == [("93.184.216.34", 80)]
    raw_http = b"".join(sent_requests).decode("latin1")
    assert "Host: cdn.example.com" in raw_http


@pytest.mark.asyncio
async def test_backend_blocks_private_mixed_ipv6_and_rebinding() -> None:
    inner = MagicMock(spec=httpcore.AsyncNetworkBackend)
    inner.connect_tcp = AsyncMock()

    # 1. Hostname resolving to a private IP
    backend_priv = SSRFValidatingNetworkBackend(
        inner=inner,
        resolver=AsyncMock(return_value=["10.0.0.5"]),
    )
    with pytest.raises(SSRFError, match="non-public IP"):
        await backend_priv.connect_tcp("evil.example.com", 443)
    inner.connect_tcp.assert_not_awaited()

    # 2. Mixed public/private DNS answers -> rejected
    backend_mixed = SSRFValidatingNetworkBackend(
        inner=inner,
        resolver=AsyncMock(return_value=["93.184.216.34", "127.0.0.1"]),
    )
    with pytest.raises(SSRFError, match="non-public IP"):
        await backend_mixed.connect_tcp("dual.example.com", 443)
    inner.connect_tcp.assert_not_awaited()

    # 3. IPv6 private destinations -> rejected
    for ipv6 in ("::1", "fc00::1", "fe80::1", "::ffff:127.0.0.1"):
        backend_v6 = SSRFValidatingNetworkBackend(
            inner=inner,
            resolver=AsyncMock(return_value=[ipv6]),
        )
        with pytest.raises(SSRFError):
            await backend_v6.connect_tcp("v6.example.com", 443)
    inner.connect_tcp.assert_not_awaited()

    # 4. DNS answer changing between validation and connection (rebinding)
    answers = [["93.184.216.34"], ["169.254.169.254"]]

    async def _flipping_resolver(hostname: str, port: int) -> list[str]:
        _ = (hostname, port)
        return answers.pop(0)

    target = await validate_url("https://rebind.example.com/a.mp4", resolver=_flipping_resolver)
    assert target.pinned_ip == "93.184.216.34"
    with pytest.raises(SSRFError):
        await verify_pinned_ip(target, resolver=_flipping_resolver)

    # Even if connect_tcp is invoked directly after DNS flips to private IP, backend blocks it
    backend_rebind = SSRFValidatingNetworkBackend(
        inner=inner,
        resolver=AsyncMock(return_value=["169.254.169.254"]),
    )
    with pytest.raises(SSRFError):
        await backend_rebind.connect_tcp("rebind.example.com", 443)
    inner.connect_tcp.assert_not_awaited()


@pytest.mark.asyncio
async def test_redirect_to_prohibited_address_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_resolver(hostname: str, port: int) -> list[str]:
        _ = port
        if hostname == "public.example.com":
            return ["93.184.216.34"]
        if hostname == "internal.local":
            return ["127.0.0.1"]
        return ["93.184.216.34"]

    monkeypatch.setattr("core.security.ssrf.default_dns_resolver", _fake_resolver)

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example.com":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/secret"})
        return httpx.Response(200, text="should-never-reach")

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler), follow_redirects=False)
    adapter = DirectMediaAdapter(http_client=client)
    with pytest.raises(MediaSaveoError) as exc_info:
        await adapter.discover("https://public.example.com/clip.mp4")
    assert exc_info.value.code == ErrorCode.UNSAFE_DESTINATION
    await client.aclose()


@pytest.mark.asyncio
async def test_allowlisted_operator_proxy_vs_arbitrary_localhost_proxy() -> None:
    trusted = "socks5://127.0.0.1:40000"
    endpoint = validate_proxy_url(trusted, trusted_proxy_url=trusted)
    assert endpoint == ("127.0.0.1", 40000)

    # Arbitrary localhost proxy without trusted match is rejected
    with pytest.raises(SSRFError, match=r"Blocked internal proxy host|non-public IP"):
        validate_proxy_url("socks5://127.0.0.1:40000", trusted_proxy_url=None)
    with pytest.raises(SSRFError):
        validate_proxy_url("http://127.0.0.1:8888", trusted_proxy_url=trusted)
    with pytest.raises(SSRFError):
        create_ssrf_safe_http_client(proxy_url="http://127.0.0.1:8888", trusted_proxy_url=trusted)

    # Backend with trusted_proxy_endpoint allows ONLY ("127.0.0.1", 40000), not other ports
    inner = MagicMock(spec=httpcore.AsyncNetworkBackend)
    inner.connect_tcp = AsyncMock(return_value=MagicMock(spec=httpcore.AsyncNetworkStream))
    backend = SSRFValidatingNetworkBackend(
        inner=inner,
        trusted_proxy_endpoint=("127.0.0.1", 40000),
    )
    await backend.connect_tcp("127.0.0.1", 40000)
    inner.connect_tcp.assert_awaited_once()

    with pytest.raises(SSRFError):
        await backend.connect_tcp("127.0.0.1", 80)
    with pytest.raises(SSRFError):
        await backend.connect_tcp("10.0.0.1", 443)
