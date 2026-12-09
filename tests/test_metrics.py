"""The Prometheus-style /metrics endpoint."""

import re

from aiohttp.test_utils import TestClient, TestServer

from raspbpi.core import Module
from raspbpi.core.web import WebServer
from raspbpi.modules.adblock import AdBlockModule
from raspbpi.modules.sysinfo import SysInfoModule

from .conftest import dns_query


class Boom(Module):
    name = "boom"

    async def on_start(self):
        raise RuntimeError("nope")


def value(text: str, name: str, labels: str = "") -> float:
    match = re.search(rf"^{re.escape(name + labels)} (\S+)$", text, re.MULTILINE)
    assert match, f"{name}{labels} missing in:\n{text}"
    return float(match.group(1))


async def make_client(manager, token=""):
    client = TestClient(TestServer(WebServer(manager, {"token": token}).build_app()))
    await client.start_server()
    return client


async def test_metrics_report_dns_temperature_uptime_and_restarts(make_manager, upstream, tmp_path):
    blocklist = tmp_path / "list.txt"
    blocklist.write_text("0.0.0.0 ads.test\n")
    manager = make_manager({
        "adblock": {"enabled": True, "listen": ["127.0.0.1"], "port": 0, "upstreams": [f"127.0.0.1:{upstream.port}"],
                    "blocklists": [str(blocklist)]},
        "sysinfo": {"enabled": True},
    })
    ad = manager.add_module(AdBlockModule)
    sysinfo = manager.add_module(SysInfoModule)
    await manager.start("adblock")
    await manager.start("sysinfo")
    client = await make_client(manager)
    try:
        sysinfo.latest = {"cpu_temp_c": 51.5, "system_uptime_h": 2.0}
        await dns_query(ad.server.port, "ads.test")
        await dns_query(ad.server.port, "ads.test")
        await dns_query(ad.server.port, "fine.example")
        manager.entries["adblock"].restarts = 2

        resp = await client.get("/metrics")
        assert resp.status == 200
        assert resp.headers["Content-Type"].startswith("text/plain; version=0.0.4")
        text = await resp.text()
        assert text.endswith("\n")
        assert value(text, "raspbpi_dns_queries_total") == 3
        assert value(text, "raspbpi_dns_blocked_queries_total") == 2
        assert value(text, "raspbpi_cpu_temperature_celsius") == 51.5
        assert value(text, "raspbpi_system_uptime_seconds") == 7200
        assert value(text, "raspbpi_uptime_seconds") >= 0
        assert value(text, "raspbpi_module_restarts_total", '{module="adblock"}') == 2
        assert value(text, "raspbpi_module_up", '{module="sysinfo"}') == 1
        assert "# TYPE raspbpi_dns_queries_total counter" in text
        assert "# HELP raspbpi_cpu_temperature_celsius" in text
    finally:
        await client.close()
        await manager.shutdown()


async def test_metrics_skip_what_is_not_running(make_manager):
    manager = make_manager({})
    manager.add_module(AdBlockModule)
    manager.add_module(SysInfoModule)
    client = await make_client(manager)
    try:
        text = await (await client.get("/metrics")).text()
        assert "raspbpi_dns_queries_total" not in text
        assert "raspbpi_cpu_temperature_celsius" not in text
        assert value(text, "raspbpi_module_up", '{module="adblock"}') == 0
        assert value(text, "raspbpi_uptime_seconds") >= 0
    finally:
        await client.close()


async def test_metrics_count_automatic_restarts(make_manager, monkeypatch):
    from raspbpi.core import manager as manager_mod

    monkeypatch.setattr(manager_mod, "RESTART_BASE_DELAY", 0.01)
    manager = make_manager({"boom": {"enabled": True}})
    manager.add_module(Boom)
    await manager.start_enabled()  # fails to start, retries by itself
    client = await make_client(manager)
    try:
        import asyncio

        for _ in range(300):
            if manager.entries["boom"].restarts >= 2:
                break
            await asyncio.sleep(0.01)
        text = await (await client.get("/metrics")).text()
        assert value(text, "raspbpi_module_restarts_total", '{module="boom"}') >= 2
    finally:
        await client.close()
        await manager.shutdown()


async def test_metrics_need_the_dashboard_code_when_one_is_set(make_manager):
    manager = make_manager({})
    client = await make_client(manager, token="secret")
    try:
        assert (await client.get("/metrics")).status == 401
        assert (await client.get("/metrics", headers={"Authorization": "Bearer secret"})).status == 200
    finally:
        await client.close()
