import asyncio
import struct
from typing import Any

import pytest
from dnslib import QTYPE, RR, TXT, A, DNSRecord

from raspbpi.core.config import DEFAULT_CONFIG, deep_merge
from raspbpi.core.manager import ModuleManager


class FakeUpstream:
    """Tiny authoritative-ish DNS server for tests (UDP + TCP on one port).

    * ``*.nx.test``   -> NXDOMAIN
    * ``big.test``    -> many TXT records (forces truncation / TCP)
    * anything else   -> A 1.2.3.4, TTL 300
    """

    def __init__(self) -> None:
        self.port = 0
        self.udp_queries = 0
        self.tcp_queries = 0
        self._transport: Any = None
        self._server: Any = None

    def answer(self, data: bytes) -> bytes:
        req = DNSRecord.parse(data)
        reply = req.reply()
        name = str(req.q.qname).rstrip(".").lower()
        if name.endswith("nx.test"):
            reply.header.rcode = 3
        elif name == "big.test":
            for i in range(40):
                reply.add_answer(RR(req.q.qname, QTYPE.TXT, rdata=TXT("x" * 60 + str(i)), ttl=300))
        elif req.q.qtype == QTYPE.A:
            reply.add_answer(RR(req.q.qname, QTYPE.A, rdata=A("1.2.3.4"), ttl=300))
        return reply.pack()

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        outer = self

        class Proto(asyncio.DatagramProtocol):
            def connection_made(self, transport: Any) -> None:
                self.transport = transport

            def datagram_received(self, data: bytes, addr: Any) -> None:
                outer.udp_queries += 1
                resp = outer.answer(data)
                if len(resp) > 512:  # emulate UDP limit without EDNS
                    r = DNSRecord.parse(resp)
                    r.rr = []
                    r.header.tc = 1
                    resp = r.pack()
                self.transport.sendto(resp, addr)

        self._transport, _ = await loop.create_datagram_endpoint(Proto, local_addr=("127.0.0.1", 0))
        self.port = self._transport.get_extra_info("sockname")[1]

        async def tcp(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                (n,) = struct.unpack("!H", await reader.readexactly(2))
                data = await reader.readexactly(n)
                self.tcp_queries += 1
                resp = self.answer(data)
                writer.write(struct.pack("!H", len(resp)) + resp)
                await writer.drain()
            finally:
                writer.close()

        self._server = await asyncio.start_server(tcp, "127.0.0.1", self.port)

    async def stop(self) -> None:
        self._transport.close()
        self._server.close()


@pytest.fixture
async def upstream():
    up = FakeUpstream()
    await up.start()
    yield up
    await up.stop()


@pytest.fixture
def make_manager(tmp_path):
    def _make(modules: dict[str, Any] | None = None) -> ModuleManager:
        config = deep_merge(DEFAULT_CONFIG, {"server": {"data_dir": str(tmp_path / "data")}, "modules": modules or {}})
        manager = ModuleManager(config, None)
        manager.data_dir.mkdir(parents=True, exist_ok=True)
        return manager

    return _make


async def dns_query(port: int, name: str, qtype: str = "A", tcp: bool = False, edns: bool = False) -> DNSRecord:
    q = DNSRecord.question(name, qtype)
    if edns:
        from dnslib import EDNS0

        q.add_ar(EDNS0(udp_len=1232))
    raw = await asyncio.to_thread(q.send, "127.0.0.1", port, tcp, 3)
    return DNSRecord.parse(raw)
