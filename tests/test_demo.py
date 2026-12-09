"""Demo mode: fake data, no hardware, no ports besides the dashboard."""

from aiohttp.test_utils import TestClient, TestServer

from raspbpi import demo
from raspbpi.core.config import load_config
from raspbpi.core.manager import ModuleManager
from raspbpi.core.web import WebServer


async def start_demo(tmp_path):
    manager = ModuleManager(demo.demo_config(str(tmp_path / "data")), None)
    manager.discover()
    demo.apply_demo(manager)
    await manager.start_enabled()
    server = WebServer(manager, manager.config["web"])
    client = TestClient(TestServer(server.build_app()))
    await client.start_server()
    return manager, client


def test_demo_requested_from_flag_or_environment(monkeypatch):
    monkeypatch.delenv("RASPBPI_DEMO", raising=False)
    assert not demo.demo_requested()
    assert demo.demo_requested(True)
    for value in ("1", "true", "YES"):
        monkeypatch.setenv("RASPBPI_DEMO", value)
        assert demo.demo_requested()
    monkeypatch.setenv("RASPBPI_DEMO", "0")
    assert not demo.demo_requested()


def test_demo_config_is_local_and_safe(tmp_path):
    cfg = demo.demo_config(str(tmp_path), port=9999)
    assert cfg["web"] == {**cfg["web"], "host": "127.0.0.1", "token": "", "allow_power": False, "port": 9999}
    assert cfg["web"]["hostname"] == "raspberrypi"
    assert cfg["server"]["plugin_dirs"] == []
    assert load_config(None)["web"]["host"] == "0.0.0.0"  # the real defaults are untouched


async def test_demo_runs_with_fake_sensors_and_dns_data(tmp_path):
    manager, client = await start_demo(tmp_path)
    try:
        states = {m["name"]: m["state"] for m in (await (await client.get("/api/modules")).json())["modules"]}
        assert states["sysinfo"] == states["adblock"] == "running"
        for hardware_only in ("music", "notify", "tidynook"):
            assert states.get(hardware_only, "stopped") != "running", hardware_only

        assert (await (await client.get("/api/system")).json())["hostname"] == "raspberrypi"
        now = await (await client.get("/api/m/sysinfo/now")).json()
        assert 30 < now["cpu_temp_c"] < 80 and now["mem_total_mb"] > 0
        history = await (await client.get("/api/m/sysinfo/history")).json()
        assert len(history["samples"]) >= 100

        stats = await (await client.get("/api/m/adblock/stats")).json()
        assert stats["total"] > 1000 and 0 < stats["blocked"] < stats["total"]
        assert stats["top_blocked"] and len(stats["hourly"]) == 24
        log = await (await client.get("/api/m/adblock/log?limit=20&status=blocked")).json()
        assert log["queries"] and all(q["status"] == "blocked" for q in log["queries"])
        assert (await client.get("/api/m/adblock/lists")).status == 200
        check = await (await client.get("/api/m/adblock/check?domain=doubleclick.net")).json()
        assert check["blocked"]

        assert manager.get("adblock").server.dropped == 0  # fake server: no socket opened
    finally:
        await client.close()
        await manager.shutdown()


async def test_demo_traffic_keeps_growing(tmp_path):
    import asyncio

    manager, client = await start_demo(tmp_path)
    try:
        module = manager.get("adblock")
        before = module.resolver.stats.counts["total"]
        await asyncio.sleep(3)
        assert module.resolver.stats.counts["total"] > before
    finally:
        await client.close()
        await manager.shutdown()
