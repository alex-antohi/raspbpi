"""Upstream DNS resolvers: plain UDP (TCP fallback), TCP, and DNS-over-HTTPS.

Spec strings accepted in the config:

    1.1.1.1                 UDP port 53 (TCP fallback for truncated answers)
    9.9.9.9:5353            custom port
    2606:4700:4700::1111    IPv6, or [2606:4700:4700::1111]:53
    tcp://1.1.1.1           TCP only
    https://1.1.1.1/dns-query               DNS-over-HTTPS (RFC 8484)
    https://dns.quad9.net/dns-query

Prefer IP addresses: a hostname upstream has to be resolved by the Pi
itself, which may be using this very DNS server.
"""

from __future__ import annotations

import asyncio
import contextlib
import struct
import time
from typing import Any

import aiohttp

TC_FLAG = 0x02  # in header byte 2


class UpstreamError(Exception):
    pass


def _host_port(value: str, default_port: int) -> tuple[str, int]:
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        port = int(rest[1:]) if rest.startswith(":") else default_port
    elif value.count(":") == 1:
        host, _, port_s = value.partition(":")
        port = int(port_s)
    else:  # IPv4/hostname without port, or bare IPv6
        host, port = value, default_port
    if not host or not 0 < port < 65536:
        raise ValueError(f"invalid upstream address {value!r}")
    return host, port


class Upstream:
    def __init__(self, spec: str):
        self.spec = spec
        self.ok = 0
        self.failed = 0
        self.last_error: str | None = None
        self.avg_ms: float | None = None

    async def query(self, data: bytes, timeout: float) -> bytes:
        raise NotImplementedError

    async def close(self) -> None:
        pass

    def record(self, elapsed_ms: float) -> None:
        self.ok += 1
        self.avg_ms = elapsed_ms if self.avg_ms is None else self.avg_ms * 0.9 + elapsed_ms * 0.1

    def info(self) -> dict[str, Any]:
        return {
            "upstream": self.spec,
            "ok": self.ok,
            "failed": self.failed,
            "avg_ms": round(self.avg_ms, 1) if self.avg_ms is not None else None,
            "last_error": self.last_error,
        }


class _UDPClient(asyncio.DatagramProtocol):
    def __init__(self, qid: bytes, fut: asyncio.Future[bytes]):
        self.qid = qid
        self.fut = fut

    def datagram_received(self, data: bytes, addr: Any) -> None:
        if len(data) >= 12 and data[:2] == self.qid and not self.fut.done():
            self.fut.set_result(data)

    def error_received(self, exc: Exception) -> None:
        if not self.fut.done():
            self.fut.set_exception(exc)

    def connection_lost(self, exc: Exception | None) -> None:
        if not self.fut.done():
            self.fut.set_exception(exc or ConnectionError("socket closed"))


class TCPUpstream(Upstream):
    def __init__(self, spec: str, host: str, port: int):
        super().__init__(spec)
        self.host, self.port = host, port

    async def query(self, data: bytes, timeout: float) -> bytes:
        async def _exchange() -> bytes:
            reader, writer = await asyncio.open_connection(self.host, self.port)
            try:
                writer.write(struct.pack("!H", len(data)) + data)
                await writer.drain()
                (length,) = struct.unpack("!H", await reader.readexactly(2))
                return await reader.readexactly(length)
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

        try:
            return await asyncio.wait_for(_exchange(), timeout)
        except asyncio.IncompleteReadError as exc:
            raise UpstreamError("connection closed mid-response") from exc


class UDPUpstream(Upstream):
    def __init__(self, spec: str, host: str, port: int):
        super().__init__(spec)
        self.host, self.port = host, port
        self._tcp = TCPUpstream(spec, host, port)

    async def query(self, data: bytes, timeout: float) -> bytes:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bytes] = loop.create_future()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _UDPClient(data[:2], fut), remote_addr=(self.host, self.port)
        )
        try:
            transport.sendto(data)
            response = await asyncio.wait_for(fut, timeout)
        finally:
            transport.close()
        if response[2] & TC_FLAG:  # truncated: retry over TCP
            response = await self._tcp.query(data, timeout)
        return response


class DoHUpstream(Upstream):
    def __init__(self, spec: str):
        super().__init__(spec)
        self.url = spec
        self._session: aiohttp.ClientSession | None = None

    async def query(self, data: bytes, timeout: float) -> bytes:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                trust_env=True,
                connector=aiohttp.TCPConnector(limit=16, ttl_dns_cache=3600),
            )
        # RFC 8484 recommends ID 0 for cache friendliness; restore it after.
        body = b"\x00\x00" + data[2:]
        try:
            async with self._session.post(
                self.url,
                data=body,
                headers={
                    "Content-Type": "application/dns-message",
                    "Accept": "application/dns-message",
                },
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                if resp.status != 200:
                    raise UpstreamError(f"HTTP {resp.status}")
                payload = await resp.read()
        except aiohttp.ClientError as exc:
            raise UpstreamError(str(exc) or type(exc).__name__) from exc
        if len(payload) < 12:
            raise UpstreamError("short DoH response")
        return data[:2] + payload[2:]

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None


def parse_upstream(spec: str) -> Upstream:
    spec = str(spec).strip()
    if spec.startswith("https://"):
        return DoHUpstream(spec)
    if spec.startswith("tcp://"):
        host, port = _host_port(spec[6:].rstrip("/"), 53)
        return TCPUpstream(spec, host, port)
    if spec.startswith("udp://"):
        spec = spec[6:].rstrip("/")
    if "://" in spec:
        raise ValueError(f"unsupported upstream scheme in {spec!r} (use udp://, tcp:// or https://)")
    host, port = _host_port(spec, 53)
    return UDPUpstream(spec, host, port)


class UpstreamPool:
    """Ordered failover: use the first healthy upstream, fall back to the next.

    After a failover the primary is retried again after ``retry_primary_after``
    seconds.
    """

    def __init__(self, upstreams: list[Upstream], timeout: float = 2.5, retry_primary_after: float = 60.0):
        if not upstreams:
            raise ValueError("at least one upstream is required")
        self.upstreams = upstreams
        self.timeout = timeout
        self.retry_primary_after = retry_primary_after
        self._preferred = 0
        self._preferred_since = 0.0

    async def query(self, data: bytes) -> tuple[bytes, Upstream]:
        n = len(self.upstreams)
        now = time.monotonic()
        if self._preferred and now - self._preferred_since > self.retry_primary_after:
            self._preferred = 0
        last_error: str = "no upstream"
        for i in range(n):
            idx = (self._preferred + i) % n
            upstream = self.upstreams[idx]
            started = time.monotonic()
            try:
                response = await upstream.query(data, self.timeout)
            except (OSError, TimeoutError, UpstreamError, ValueError) as exc:
                upstream.failed += 1
                upstream.last_error = str(exc) or type(exc).__name__
                last_error = f"{upstream.spec}: {upstream.last_error}"
                continue
            upstream.record((time.monotonic() - started) * 1000)
            if idx != self._preferred:
                self._preferred = idx
                self._preferred_since = time.monotonic()
            return response, upstream
        raise UpstreamError(f"all upstreams failed (last: {last_error})")

    async def close(self) -> None:
        for upstream in self.upstreams:
            await upstream.close()

    def info(self) -> list[dict[str, Any]]:
        return [u.info() for u in self.upstreams]
