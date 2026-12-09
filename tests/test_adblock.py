import asyncio
import sys

import pytest
from dnslib import RCODE

from raspbpi.modules.adblock import AdBlockModule

from .conftest import dns_query


async def start_adblock(make_manager, upstream, tmp_path, **overrides):
    blocklist = tmp_path / "list.txt"
    blocklist.write_text("0.0.0.0 ads.test\n||tracker.test^\n@@||ok.tracker.test^\n")
    cfg = {
        "enabled": True,
        "listen": ["127.0.0.1"],
        "port": 0,
        "upstreams": [f"127.0.0.1:{upstream.port}"],
        "blocklists": [str(blocklist)],
        "local_records": {"pi.home": ["192.168.1.2", "fd00::2"]},
        "denylist": ["evil.test"],
        **overrides,
    }
    manager = make_manager({"adblock": cfg})
    module = manager.add_module(AdBlockModule)
    await manager.start("adblock")
    for _ in range(100):  # wait for the background list build
        if module._last_build:
            break
        await asyncio.sleep(0.02)
    return manager, module


async def test_blocking_forwarding_and_cache(make_manager, upstream, tmp_path):
    manager, module = await start_adblock(make_manager, upstream, tmp_path)
    port = module.server.port
    try:
        r = await dns_query(port, "x.ads.test")
        assert str(r.a.rdata) == "0.0.0.0"

        r = await dns_query(port, "cdn.tracker.test", "AAAA")
        assert str(r.a.rdata) == "::"

        r = await dns_query(port, "ok.tracker.test")  # @@ exception
        assert str(r.a.rdata) == "1.2.3.4"

        r = await dns_query(port, "evil.test", "MX")  # denylist, non-A -> NODATA
        assert r.header.rcode == RCODE.NOERROR and not r.rr

        before = upstream.udp_queries
        r1 = await dns_query(port, "Mixed.Case.Example")
        r2 = await dns_query(port, "mixed.case.example")
        assert str(r1.a.rdata) == str(r2.a.rdata) == "1.2.3.4"
        assert upstream.udp_queries == before + 1  # second answer came from cache
        assert str(r2.q.qname) == "mixed.case.example."  # question echoed as asked
        assert str(r1.q.qname) == "Mixed.Case.Example."

        r = await dns_query(port, "nothing.nx.test")
        assert r.header.rcode == RCODE.NXDOMAIN

        r = await dns_query(port, "pi.home")
        assert str(r.a.rdata) == "192.168.1.2" and r.header.aa
        r = await dns_query(port, "pi.home", "AAAA")
        assert str(r.a.rdata) == "fd00::2"
        r = await dns_query(port, "2.1.168.192.in-addr.arpa", "PTR")
        assert str(r.a.rdata) == "pi.home."

        r = await dns_query(port, "ads.test", tcp=True)
        assert str(r.a.rdata) == "0.0.0.0"

        stats = module.resolver.stats.snapshot()
        assert stats["blocked"] == 4 and stats["by_status"]["cached"] == 1
        assert module.status()["domains_blocked"] == 2
    finally:
        await manager.shutdown()


async def test_truncation_and_tcp_fallback(make_manager, upstream, tmp_path):
    manager, module = await start_adblock(make_manager, upstream, tmp_path)
    port = module.server.port
    try:
        # upstream truncates over UDP -> we retry over TCP; the client without
        # EDNS gets TC and retries over TCP too.
        r = await dns_query(port, "big.test", "TXT")
        assert r.header.tc == 1
        assert upstream.tcp_queries == 1
        r = await dns_query(port, "big.test", "TXT", tcp=True)
        assert len(r.rr) == 40
    finally:
        await manager.shutdown()


async def test_pause_nxdomain_mode_and_servfail(make_manager, upstream, tmp_path):
    manager, module = await start_adblock(make_manager, upstream, tmp_path, blocking_mode="nxdomain")
    port = module.server.port
    try:
        r = await dns_query(port, "ads.test")
        assert r.header.rcode == RCODE.NXDOMAIN
        module.resolver.paused_until = 1e12
        r = await dns_query(port, "ads.test")
        assert str(r.a.rdata) == "1.2.3.4"
        module.resolver.paused_until = 0

        await upstream.stop()
        module.resolver.cache.clear()
        module.pools[0].timeout = 0.3
        r = await dns_query(port, "down.example", edns=True)
        assert r.header.rcode == RCODE.SERVFAIL
    finally:
        await manager.shutdown()


async def test_port_in_use_is_reported(make_manager, upstream, tmp_path):
    manager, module = await start_adblock(make_manager, upstream, tmp_path)
    try:
        manager2 = make_manager(
            {"adblock": {"listen": ["127.0.0.1"], "port": module.server.port, "upstreams": ["1.1.1.1"], "blocklists": []}}
        )
        m2 = manager2.add_module(AdBlockModule)
        manager2.entries["adblock"].autorestart = False
        try:
            await manager2.start("adblock")
        except Exception as exc:  # noqa: BLE001
            assert "already in use" in str(exc)
        assert m2.state.value == "failed"
        await manager2.shutdown()
    finally:
        await manager.shutdown()


async def test_runtime_allow_and_deny(make_manager, upstream, tmp_path):
    manager, module = await start_adblock(make_manager, upstream, tmp_path)
    port = module.server.port
    try:
        from aiohttp.test_utils import make_mocked_request

        class Req:
            def __init__(self, body):
                self._body = body
                self.can_read_body = True

            async def json(self):
                return self._body

        await module._api_allow(Req({"domain": "ads.test"}))
        r = await dns_query(port, "ads.test")
        assert str(r.a.rdata) == "1.2.3.4"
        await module._api_deny(Req({"domain": "fine.example"}))
        r = await dns_query(port, "www.fine.example")
        assert str(r.a.rdata) == "0.0.0.0"
        assert module._load_custom() == {"allow": ["ads.test"], "deny": ["fine.example"]}
        check = await module._api_check(make_mocked_request("GET", "/?domain=www.fine.example"))
        assert check["blocked"] and check["source"] == "denylist"
    finally:
        await manager.shutdown()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Linux bind rules: on Windows 0.0.0.0 can share a port with 127.0.0.53, so there is no EADDRINUSE to fall back from",
)
async def test_falls_back_to_lan_address_when_a_local_stub_holds_the_port(make_manager, upstream, tmp_path, monkeypatch):
    """systemd-resolved style: something listens on 127.0.0.53:53 only."""
    import socket

    from raspbpi.modules.adblock import server as server_mod

    stub_udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    stub_udp.bind(("127.0.0.53", 0))
    port = stub_udp.getsockname()[1]
    stub_tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    stub_tcp.bind(("127.0.0.53", port))
    stub_tcp.listen()
    monkeypatch.setattr(server_mod, "lan_addresses", lambda: ["127.0.0.1"])  # "the Pi's LAN address" in this test
    try:
        manager, module = await start_adblock(make_manager, upstream, tmp_path, listen=["0.0.0.0"], port=port)
        try:
            assert module.server.addresses == ["127.0.0.1"]
            r = await dns_query(port, "x.ads.test")
            assert str(r.a.rdata) == "0.0.0.0"
        finally:
            await manager.shutdown()
    finally:
        stub_udp.close()
        stub_tcp.close()
