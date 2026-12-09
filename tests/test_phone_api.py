"""Endpoints used by the phone dashboard: logs, system info, power, PWA files."""

import asyncio
import logging

import pytest
from aiohttp.test_utils import TestClient, TestServer

from raspbpi.core import system as system_mod
from raspbpi.core.logbuffer import LOG_BUFFER, LogBuffer
from raspbpi.core.web import WebServer

AUTH = {"Authorization": "Bearer t"}


@pytest.fixture
async def client(make_manager):
    restarts = []
    manager = make_manager()
    server = WebServer(manager, {"token": "t"}, on_restart=lambda: restarts.append(1))
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    c.restarts = restarts
    c.web = server
    yield c
    await c.close()


def test_log_buffer_filters():
    buf = LogBuffer(capacity=3)
    logger = logging.getLogger("raspbpi.test-buffer")
    logger.propagate = False
    logger.addHandler(buf)
    logger.setLevel(logging.DEBUG)
    for i in range(5):
        logger.info("line %d", i)
    logger.warning("careful")
    try:
        raise ValueError("boom")
    except ValueError:
        logger.exception("it broke")
    records = buf.get()
    assert len(records) == 3  # capacity
    assert [r["message"].splitlines()[0] for r in records] == ["line 4", "careful", "it broke"]
    assert "ValueError: boom" in records[-1]["message"]
    assert [r["level"] for r in buf.get(min_level=logging.WARNING)] == ["WARNING", "ERROR"]
    assert buf.get(after=buf.last_id) == []
    assert buf.get(logger_prefix="raspbpi.test") == []  # prefix must match a whole name
    assert len(buf.get(logger_prefix="raspbpi.test-buffer")) == 3


async def test_logs_endpoint(client):
    logging.getLogger().addHandler(LOG_BUFFER)
    try:
        logging.getLogger("raspbpi.adblock").warning("from adblock")
        logging.getLogger("raspbpi.music").warning("from music")
        r = await client.get("/api/logs?module=adblock&level=WARNING", headers=AUTH)
        data = await r.json()
        assert [x["message"] for x in data["logs"]][-1] == "from adblock"
        assert all(x["logger"] == "raspbpi.adblock" for x in data["logs"])
        r = await client.get(f"/api/logs?after={data['last_id']}", headers=AUTH)
        assert (await r.json())["logs"] == []
        assert (await client.get("/api/logs")).status == 401
    finally:
        logging.getLogger().removeHandler(LOG_BUFFER)


async def test_system_info_and_restart(client):
    r = await client.get("/api/system", headers=AUTH)
    info = await r.json()
    assert info["hostname"] and info["allow_power"] is True and "version" in info
    r = await client.post("/api/system/restart", headers=AUTH)
    assert r.status == 200
    await asyncio.sleep(0.7)  # restart fires after the response
    assert client.restarts == [1]


async def test_power_calls_systemctl(client, monkeypatch):
    calls = []

    class FakeProc:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def fake_exec(*cmd, **kwargs):
        calls.append(cmd)
        return FakeProc()

    monkeypatch.setattr(system_mod.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(system_mod.asyncio, "create_subprocess_exec", fake_exec)
    r = await client.post("/api/system/reboot", headers=AUTH)
    assert r.status == 200
    assert calls == [("systemctl", "--no-ask-password", "reboot")]

    FakeProc.returncode = 1

    async def denied(self):
        return b"", b"Access denied"

    monkeypatch.setattr(FakeProc, "communicate", denied)
    r = await client.post("/api/system/shutdown", headers=AUTH)
    assert r.status == 500
    assert "polkit" in (await r.json())["error"]

    client.web.allow_power = False
    r = await client.post("/api/system/reboot", headers=AUTH)
    assert r.status == 403


async def test_pwa_files_are_served(client):
    r = await client.get("/manifest.webmanifest")
    assert r.status == 200 and r.content_type == "application/manifest+json"
    manifest = await r.json(content_type=None)
    assert manifest["display"] == "standalone"
    for icon in manifest["icons"]:
        assert (await client.get(icon["src"])).status == 200, icon["src"]
    r = await client.get("/sw.js")
    assert r.status == 200 and r.content_type == "application/javascript"
    r = await client.get("/")
    assert 'rel="manifest"' in await r.text()
