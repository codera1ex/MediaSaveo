"""In-process SSRF-enforcing local HTTP forward/CONNECT egress proxy for extractors."""

import asyncio
import contextlib
import ipaddress
from urllib.parse import urlsplit

from core.security.ssrf import (
    DNSResolver,
    SSRFError,
    default_dns_resolver,
    validate_ip_address,
    validate_url,
)

_MAX_HEADER_BYTES = 65_536


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65_536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (OSError, asyncio.CancelledError):
        pass
    finally:
        with contextlib.suppress(OSError):
            writer.close()


class SSRFEgressProxy:
    """Loopback-only HTTP proxy that enforces SSRF IP validation and DNS pinning per connection."""

    def __init__(
        self,
        *,
        allow_non_standard_ports: bool = False,
        resolver: DNSResolver | None = None,
        connect_timeout_seconds: float = 10.0,
    ) -> None:
        self._allow_non_standard_ports = allow_non_standard_ports
        self._resolver = resolver
        self._connect_timeout = connect_timeout_seconds
        self._server: asyncio.AbstractServer | None = None
        self.port: int | None = None
        self.blocked_targets: list[tuple[str, str]] = []
        self.allowed_targets: list[tuple[str, int]] = []

    @property
    def proxy_url(self) -> str:
        if self.port is None:
            raise RuntimeError("SSRFEgressProxy has not been started.")
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> str:
        self._server = await asyncio.start_server(
            self._handle_client,
            host="127.0.0.1",
            port=0,
        )
        sockets = self._server.sockets
        if not sockets:
            raise RuntimeError("SSRFEgressProxy failed to bind loopback socket.")
        self.port = int(sockets[0].getsockname()[1])
        return self.proxy_url

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        self.port = None

    async def __aenter__(self) -> str:
        return await self.start()

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()

    async def _send_error(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        body: str,
    ) -> None:
        payload = body.encode("utf-8", errors="replace")
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(payload)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        with contextlib.suppress(OSError):
            writer.write(header + payload)
            await writer.drain()
            writer.close()

    async def _resolve_and_pin_host_port(self, host: str, port: int) -> str:
        fake_scheme = "https" if port == 443 else "http"
        target = await validate_url(
            f"{fake_scheme}://{host}:{port}/",
            allow_non_standard_ports=self._allow_non_standard_ports,
            resolver=self._resolver or default_dns_resolver,
        )
        return target.pinned_ip

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_head = await asyncio.wait_for(
                client_reader.readuntil(b"\r\n\r\n"),
                timeout=10.0,
            )
        except Exception:
            with contextlib.suppress(OSError):
                client_writer.close()
            return

        if len(raw_head) > _MAX_HEADER_BYTES:
            await self._send_error(
                client_writer, 431, "Request Header Fields Too Large", "Too large"
            )
            return

        head_text = raw_head.decode("latin1")
        lines = head_text.split("\r\n")
        if not lines or not lines[0]:
            await self._send_error(client_writer, 400, "Bad Request", "Empty request line")
            return

        parts = lines[0].split(" ", 2)
        if len(parts) != 3:
            await self._send_error(client_writer, 400, "Bad Request", "Malformed request line")
            return

        method, target, version = parts[0].upper(), parts[1], parts[2]
        if method == "CONNECT":
            await self._handle_connect(target, client_reader, client_writer)
            return
        await self._handle_http(method, target, version, lines[1:], client_reader, client_writer)

    async def _handle_connect(
        self,
        authority: str,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        parsed = urlsplit(f"https://{authority}")
        host = (parsed.hostname or "").strip().strip("[]").rstrip(".").lower()
        try:
            port = parsed.port or 443
        except ValueError:
            await self._send_error(client_writer, 400, "Bad Request", "Invalid CONNECT port")
            return

        try:
            try:
                ipaddress.ip_address(host)
                validate_ip_address(host)
            except ValueError:
                pass
            pinned_ip = await self._resolve_and_pin_host_port(host, port)
        except SSRFError as exc:
            self.blocked_targets.append((authority, exc.reason_code))
            await self._send_error(client_writer, 403, "Forbidden", f"SSRF blocked: {exc}")
            return

        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(pinned_ip, port),
                timeout=self._connect_timeout,
            )
        except OSError as exc:
            await self._send_error(
                client_writer, 502, "Bad Gateway", f"Upstream connect failed: {exc}"
            )
            return

        self.allowed_targets.append((pinned_ip, port))
        client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await client_writer.drain()
        await asyncio.gather(
            _pipe(client_reader, up_writer),
            _pipe(up_reader, client_writer),
            return_exceptions=True,
        )

    async def _handle_http(
        self,
        method: str,
        target_url: str,
        version: str,
        header_lines: list[str],
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        try:
            validated = await validate_url(
                target_url,
                allow_non_standard_ports=self._allow_non_standard_ports,
                resolver=self._resolver or default_dns_resolver,
            )
        except SSRFError as exc:
            self.blocked_targets.append((target_url, exc.reason_code))
            await self._send_error(client_writer, 403, "Forbidden", f"SSRF blocked: {exc}")
            return

        parsed = urlsplit(validated.url)
        origin_path = parsed.path or "/"
        if parsed.query:
            origin_path = f"{origin_path}?{parsed.query}"

        filtered_headers: list[str] = []
        has_host = False
        for line in header_lines:
            if not line:
                continue
            low = line.lower()
            if low.startswith(("proxy-connection:", "proxy-authorization:", "connection:")):
                continue
            if low.startswith("host:"):
                has_host = True
            filtered_headers.append(line)
        if not has_host:
            filtered_headers.insert(0, f"Host: {parsed.netloc}")
        filtered_headers.append("Connection: close")

        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(validated.pinned_ip, validated.port),
                timeout=self._connect_timeout,
            )
        except OSError as exc:
            await self._send_error(
                client_writer, 502, "Bad Gateway", f"Upstream connect failed: {exc}"
            )
            return

        self.allowed_targets.append((validated.pinned_ip, validated.port))
        req_head = (
            f"{method} {origin_path} {version}\r\n" + "\r\n".join(filtered_headers) + "\r\n\r\n"
        )
        up_writer.write(req_head.encode("latin1"))
        await up_writer.drain()
        await asyncio.gather(
            _pipe(client_reader, up_writer),
            _pipe(up_reader, client_writer),
            return_exceptions=True,
        )
