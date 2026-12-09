"""Alerts: the bus, who raises them, and delivery to ntfy."""

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from raspbpi.core import FatalModuleError, Module, ModuleState
from raspbpi.core import manager as manager_mod
from raspbpi.core.alerts import HIGH, LOW, AlertBus
from raspbpi.core.manager import ModuleError
from raspbpi.core.server import startup_alert
from raspbpi.core.web import WebServer
from raspbpi.modules.notify import NotifyModule
from raspbpi.modules.sysinfo import SysInfoModule


def titles(manager):
    return [a.title for a in manager.alerts.history]


# ------------------------------------------------------------------- bus
def test_bus_history_listeners_and_filters():
    bus = AlertBus(history=3)
    seen = []
    bus.add_listener(seen.append)
    bus.add_listener(lambda a: 1 / 0)  # broken listener must not break notify()
    for i in range(4):
        bus.notify(f"t{i}", priority=HIGH if i % 2 else LOW)
    assert [a.title for a in bus.history] == ["t1", "t2", "t3"]
    assert [a.title for a in seen] == ["t0", "t1", "t2", "t3"]
    assert [a["title"] for a in bus.recent(min_priority=HIGH)] == ["t3", "t1"]  # newest first
    assert bus.notify("x", priority=99).priority == 5


# --------------------------------------------------------------- manager
class Flaky(Module):
    name = "flaky"

    async def on_start(self):
        self.starts = getattr(self, "starts", 0) + 1
        if self.starts in (2, 3):  # fails twice while restarting, then works
            raise RuntimeError("still broken")
        if self.starts == 1:
            async def boom():
                await asyncio.sleep(0.01)
                raise RuntimeError("kaboom")

            self.create_task(boom())


class NoToken(Module):
    name = "notoken"

    async def on_start(self):
        raise FatalModuleError("no token")


async def wait_for(cond, timeout=3.0):
    for _ in range(int(timeout / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timeout")


async def test_crash_alerts_once_then_recovers(make_manager, monkeypatch):
    monkeypatch.setattr(manager_mod, "RESTART_BASE_DELAY", 0.02)
    m = make_manager({"flaky": {"enabled": True}})
    flaky = m.add_module(Flaky)
    await m.start("flaky")
    await wait_for(lambda: flaky.starts == 4 and flaky.state is ModuleState.RUNNING)
    # one alert for the whole failure streak, one when it's back
    assert titles(m) == ["flaky crashed", "flaky is running again"]
    first = m.alerts.history[0]
    assert first.priority == HIGH and "kaboom" in first.message and "Retrying" in first.message
    await m.shutdown()


async def test_boot_failure_alerts_but_dashboard_start_does_not(make_manager):
    m = make_manager({"notoken": {"enabled": True}})
    m.add_module(NoToken)
    await m.start_enabled()  # automatic (boot): alert
    assert titles(m) == ["notoken failed to start"]
    assert "Not retrying" in m.alerts.history[0].message
    with pytest.raises(ModuleError):
        await m.start("notoken", persist=True)  # you clicked it and can see the error
    assert len(m.alerts.history) == 1


def test_startup_alert_variants(make_manager):
    m = make_manager()
    startup_alert(m, unclean=True, uptime=40)
    startup_alert(m, unclean=True, uptime=9000)
    startup_alert(m, unclean=False, uptime=40)
    startup_alert(m, unclean=False, uptime=9000)
    got = [(a.title, a.priority) for a in m.alerts.history]
    assert got == [
        ("Pi restarted unexpectedly", HIGH),
        ("raspbpi restarted after a crash", HIGH),
        ("Pi is up", LOW),
        ("raspbpi restarted", LOW),
    ]


# ---------------------------------------------------------------- health
def sample(temp=50.0, raw="0x0", disk=10.0, mem=500):
    return {"cpu_temp_c": temp, "throttled": {"raw": raw, "flags": []}, "disk_free_gb": disk, "mem_available_mb": mem}


def test_sysinfo_alerts_have_hysteresis(make_manager):
    m = make_manager()
    s = SysInfoModule(m, dict(SysInfoModule.default_config), m.data_dir / "sysinfo")
    s._active = set()
    s.check_alerts(sample(temp=80))
    s.check_alerts(sample(temp=79))  # still hot: no repeat
    s.check_alerts(sample(temp=72))  # within 5 °C of the limit: still armed
    s.check_alerts(sample(temp=81))
    s.check_alerts(sample(temp=60))  # cooled down: re-armed
    s.check_alerts(sample(temp=77))
    assert titles(m) == ["Pi is hot: 80 °C", "Pi is hot: 77 °C"]
    s.check_alerts(sample(raw="0x50000"))  # under-voltage occurred (bit 16)
    s.check_alerts(sample(raw="0x50005"))
    s.check_alerts(sample(disk=0.4, mem=20))
    assert titles(m)[2:] == ["Under-voltage detected", "SD card almost full: 0.4 GB free", "Pi is low on memory: 20 MB left"]


def test_dns_down_and_back(make_manager):
    from types import SimpleNamespace

    from raspbpi.modules.adblock import AdBlockModule

    m = make_manager()
    ab = AdBlockModule(m, dict(AdBlockModule.default_config), m.data_dir / "adblock")
    up = SimpleNamespace(ok=10, failed=0, spec="1.1.1.1", last_error=None)
    ab.pools = [SimpleNamespace(upstreams=[up])]
    ab.check_dns_health()  # baseline
    up.failed, up.last_error = 5, "timed out"
    ab.check_dns_health()
    up.failed = 9
    ab.check_dns_health()  # still down: no repeat
    up.ok = 11
    ab.check_dns_health()
    assert titles(m) == ["Internet/DNS looks down", "DNS is working again"]
    assert "timed out" in m.alerts.history[0].message


# ---------------------------------------------------------------- notify
class FakeNtfy:
    def __init__(self):
        self.received = []
        self.fail_with = None  # HTTP status to return instead of 200

    async def handle(self, request):
        if self.fail_with:
            return web.Response(status=self.fail_with, text="nope")
        self.received.append((await request.json(), request.headers.get("Authorization")))
        return web.json_response({"id": "x"})


@pytest.fixture
async def ntfy():
    fake = FakeNtfy()
    app = web.Application()
    app.router.add_post("/", fake.handle)
    server = TestServer(app)
    await server.start_server()
    fake.url = str(server.make_url("")).rstrip("/")
    yield fake
    await server.close()


async def start_notify(make_manager, ntfy, **cfg):
    m = make_manager({"notify": {"server": ntfy.url, "topic": "raspbpi-test123", "click_url": "https://pi.example", **cfg}})
    m.config["web"]["enabled"] = True
    module = m.add_module(NotifyModule)
    await m.start("notify")
    return m, module


async def test_notify_pushes_to_ntfy(make_manager, ntfy):
    m, mod = await start_notify(make_manager, ntfy, token="secret")
    try:
        m.notify("music crashed", "boom", source="music", kind="module_failed", priority=HIGH, tags=["warning"], view="music")
        await wait_for(lambda: len(ntfy.received) == 1)
        payload, auth = ntfy.received[0]
        assert payload == {
            "topic": "raspbpi-test123", "title": "music crashed", "message": "boom",
            "priority": 4, "tags": ["warning"], "click": "https://pi.example/#music",
        }
        assert auth == "Bearer secret"
        # "received" fires when the fake server gets the request; the module counts it
        # as sent a moment later, when the response arrives (a race, easy to hit on Windows).
        await wait_for(lambda: mod.status()["sent"] == 1)
    finally:
        await m.shutdown()


async def test_notify_filters_repeats_priority_and_categories(make_manager, ntfy):
    m, mod = await start_notify(make_manager, ntfy, min_priority=3, events={"health": False})
    try:
        m.notify("same", priority=4)
        m.notify("same", priority=4)  # repeat within repeat_minutes: held back
        m.notify("quiet", priority=2)  # below min_priority
        m.notify("hot", priority=4, kind="health")  # category off
        m.notify("other", priority=3)
        mod.notify("Test", kind="test", priority=1)  # tests always go through
        await wait_for(lambda: len(ntfy.received) == 3)
        await asyncio.sleep(0.05)
        assert [p["title"] for p, _ in ntfy.received] == ["same", "other", "Test"]
        assert mod.stats["suppressed"] == 1
    finally:
        await m.shutdown()


async def test_notify_retries_until_ntfy_is_reachable(make_manager, ntfy, monkeypatch):
    monkeypatch.setattr(NotifyModule, "RETRY_BASE", 0.05)
    ntfy.fail_with = 503
    m, mod = await start_notify(make_manager, ntfy)
    try:
        m.notify("internet down", priority=4)
        await wait_for(lambda: mod.stats["failed_attempts"] >= 2)
        assert mod.status()["pending"] == 1 and "503" in mod.status()["last_error"]
        ntfy.fail_with = None
        await wait_for(lambda: len(ntfy.received) == 1)
        await wait_for(lambda: mod.status()["pending"] == 0 and mod.status()["last_error"] is None)

        ntfy.fail_with = 400  # rejected: retrying won't help, so it's dropped
        m.notify("bad", priority=4)
        await wait_for(lambda: mod.stats["dropped"] == 1)
    finally:
        await m.shutdown()


async def test_notify_requires_a_real_topic(make_manager, ntfy):
    m = make_manager({"notify": {"server": ntfy.url, "topic": "GENERATED-TOPIC"}})
    mod = m.add_module(NotifyModule)
    with pytest.raises(ModuleError, match="topic"):
        await m.start("notify", persist=True)
    assert mod.state is ModuleState.FAILED


async def test_notifications_api(make_manager, ntfy):
    m, mod = await start_notify(make_manager, ntfy)
    client = TestClient(TestServer(WebServer(m, {"token": "t"}).build_app()))
    await client.start_server()
    auth = {"Authorization": "Bearer t"}
    try:
        r = await client.post("/api/notifications", headers=auth, json={"title": "Backup done", "message": "42 GB", "priority": 3})
        assert (await r.json())["source"] == "api"
        assert (await client.post("/api/notifications", headers=auth, json={})).status == 400
        r = await client.post("/api/m/notify/test", headers=auth)
        assert r.status == 200
        await wait_for(lambda: len(ntfy.received) == 2)
        r = await client.get("/api/notifications?limit=5", headers=auth)
        assert [a["title"] for a in (await r.json())["alerts"]] == ["Test from raspbpi", "Backup done"]
    finally:
        await client.close()
        await m.shutdown()


def test_cli_notify_sends_alert(monkeypatch):
    from raspbpi import cli

    sent = {}

    def fake_request(self, method, path, body=None):
        sent.update(method=method, path=path, body=body)
        return {}

    monkeypatch.setattr(cli.Client, "request", fake_request)
    assert cli.main(["--url", "http://x", "--token", "t", "notify", "Backup done", "42 GB", "-p", "4"]) == 0
    assert sent == {"method": "POST", "path": "notifications",
                    "body": {"title": "Backup done", "message": "42 GB", "priority": 4, "source": "cli"}}
    json.dumps(sent)


def test_alerts_in_romanian(make_manager):
    from raspbpi.core import i18n

    i18n.set_language("ro")
    try:
        m = make_manager()
        startup_alert(m, unclean=True, uptime=40)
        s = SysInfoModule(m, dict(SysInfoModule.default_config), m.data_dir / "sysinfo")
        s._active = set()
        s.check_alerts(sample(temp=80))
        assert titles(m) == ["Pi-ul a repornit neașteptat", "Pi-ul e fierbinte: 80 °C"]
        assert m.alerts.history[0].message.startswith("Pană de curent sau eroare? Rulează: nimic")
    finally:
        i18n.set_language("en")
    assert i18n.tr("Pi is up") == "Pi is up"


async def test_not_configured_is_shown_but_not_pushed(make_manager):
    from raspbpi.core import NotConfiguredError

    class NeedsToken(Module):
        name = "needstoken"

        async def on_start(self):
            raise NotConfiguredError("no token yet")

    m = make_manager({"needstoken": {"enabled": True}})
    mod = m.add_module(NeedsToken)
    await m.start_enabled()
    assert mod.state is ModuleState.FAILED and "no token yet" in mod.error
    assert list(m.alerts.history) == []
