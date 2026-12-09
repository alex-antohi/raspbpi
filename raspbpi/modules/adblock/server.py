"""UDP + TCP DNS listeners."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import socket
import struct
from collections.abc import Awaitable, Callable
from typing import Any

from ...core.net import lan_addresses

log = logging.getLogger("raspbpi.adblock")

QueryHandler = Callable[[bytes, str, str], Awaitable["bytes | None"]]

TCP_IDLE_TIMEOUT = 10.0


def _bind(host: str, port: int, kind: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, kind)
    try:
        if kind == socket.SOCK_STREAM:  # (not for UDP: would allow silent double binds)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            # lets "0.0.0.0" and "::" be configured side by side
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind((host, port))
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


class _UDPProtocol(asyncio.DatagramProtocol):
    def __init__(self, server: DNSServer):
        self.server = server
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: Any) -> None:
        self.server._spawn(self._respond(data, addr))

    async def _respond(self, data: bytes, addr: Any) -> None:
        response = await self.server.handler(data, addr[0], "udp")
        if response and self.transport is not None and not self.transport.is_closing():
            self.transport.sendto(response, addr)

    def error_received(self, exc: Exception) -> None:
        log.debug("UDP error: %s", exc)


class DNSServer:
    def __init__(
        self,
        handler: QueryHandler,
        addresses: list[str],
        port: int,
        max_inflight: int = 512,
        max_tcp_clients: int = 64,
    ):
        self.handler = handler
        self.addresses = addresses
        self.port = port
        self.max_inflight = max_inflight
        self.max_tcp_clients = max_tcp_clients
        self.dropped = 0
        self._udp: list[asyncio.DatagramTransport] = []
        self._tcp: list[asyncio.base_events.Server] = []
        self._inflight: set[asyncio.Task[Any]] = set()
        self._tcp_writers: set[asyncio.StreamWriter] = set()

    @property
    def bound(self) -> list[str]:
        return [f"[{a}]:{self.port}" if ":" in a else f"{a}:{self.port}" for a in self.addresses]

    async def start(self) -> None:
        bound: list[str] = []
        try:
            for host in self.addresses:
                try:
                    await self._listen(host)
                    bound.append(host)
                except OSError as exc:
                    # A local-only DNS helper (e.g. systemd-resolved on 127.0.0.53:53)
                    # blocks the catch-all address but not the LAN address.
                    fallback = lan_addresses() if host == "0.0.0.0" and exc.errno == errno.EADDRINUSE else []
                    if not fallback:
                        raise
                    for ip in fallback:
                        await self._listen(ip)
                        bound.append(ip)
                    log.warning(
                        "Port %d is taken on 0.0.0.0 (probably a local-only DNS helper); listening on %s instead",
                        self.port, ", ".join(fallback),
                    )
        except BaseException:
            await self.stop()
            raise
        self.addresses = bound

    async def _listen(self, host: str) -> None:
        """Bind UDP and TCP on ``host`` (both or neither)."""
        udp_sock = _bind(host, self.port, socket.SOCK_DGRAM)
        try:
            port = self.port or udp_sock.getsockname()[1]  # port 0 (tests): same port for TCP
            tcp_sock = _bind(host, port, socket.SOCK_STREAM)
        except BaseException:
            udp_sock.close()
            raise
        self.port = port
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(lambda: _UDPProtocol(self), sock=udp_sock)
        self._udp.append(transport)
        server = await asyncio.start_server(self._tcp_client, sock=tcp_sock)
        self._tcp.append(server)

    async def stop(self) -> None:
        for transport in self._udp:
            transport.close()
        for server in self._tcp:
            server.close()
        for writer in list(self._tcp_writers):
            writer.close()
        for server in self._tcp:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), 2)
        self._udp.clear()
        self._tcp.clear()
        for task in list(self._inflight):
            task.cancel()
        if self._inflight:
            await asyncio.wait(self._inflight, timeout=2)

    def _spawn(self, coro: Any) -> None:
        if len(self._inflight) >= self.max_inflight:
            coro.close()
            self.dropped += 1
            return
        task = asyncio.get_running_loop().create_task(coro)
        self._inflight.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._inflight.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("DNS handler error", exc_info=task.exception())

    async def _tcp_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername") or ("?",)
        if len(self._tcp_writers) >= self.max_tcp_clients:
            writer.close()
            return
        self._tcp_writers.add(writer)
        try:
            while True:
                header = await asyncio.wait_for(reader.readexactly(2), TCP_IDLE_TIMEOUT)
                (length,) = struct.unpack("!H", header)
                data = await asyncio.wait_for(reader.readexactly(length), TCP_IDLE_TIMEOUT)
                response = await self.handler(data, peer[0], "tcp")
                if response is None:
                    break
                writer.write(struct.pack("!H", len(response)) + response)
                await writer.drain()
        except (asyncio.IncompleteReadError, TimeoutError, ConnectionError):
            pass
        finally:
            self._tcp_writers.discard(writer)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
