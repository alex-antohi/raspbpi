from aiohttp.test_utils import TestClient, TestServer

from raspbpi.core import Module, Route
from raspbpi.core.web import WebServer, read_json


class Echo(Module):
    name = "echo"
    description = "test module"

    def api_routes(self):
        return [Route("POST", "say", self._say), Route("GET", "ping", self._ping)]

    async def _say(self, request):
        body = await read_json(request)
        return {"said": body.get("text")}

    async def _ping(self, request):
        return None


async def make_client(make_manager, token="secret"):
    manager = make_manager({"echo": {"enabled": False}})
    manager.add_module(Echo)
    server = WebServer(manager, {"token": token})
    client = TestClient(TestServer(server.build_app()))
    await client.start_server()
    return manager, client


async def test_auth_and_lifecycle(make_manager):
    manager, client = await make_client(make_manager)
    auth = {"Authorization": "Bearer secret"}
    try:
        assert (await client.get("/api/health")).status == 200
        assert (await client.get("/api/modules")).status == 401
        assert (await client.get("/api/modules", headers={"Authorization": "Bearer nope"})).status == 401

        r = await client.get("/api/modules", headers=auth)
        names = [m["name"] for m in (await r.json())["modules"]]
        assert names == ["echo"]

        r = await client.get("/api/m/echo/ping", headers=auth)
        assert r.status == 409  # not running

        r = await client.post("/api/modules/echo/start", headers=auth)
        assert r.status == 200 and (await r.json())["state"] == "running"
        assert manager.is_enabled("echo")

        r = await client.post("/api/m/echo/say", json={"text": "hi"}, headers=auth)
        assert (await r.json()) == {"said": "hi"}
        r = await client.get("/api/m/echo/ping", headers=auth)
        assert (await r.json()) == {"ok": True}
        assert (await client.get("/api/m/echo/say", headers=auth)).status == 405
        assert (await client.get("/api/m/echo/nope", headers=auth)).status == 404
        assert (await client.get("/api/modules/missing", headers=auth)).status == 404

        r = await client.post("/api/modules/echo/stop", headers=auth)
        assert (await r.json())["state"] == "stopped"
        assert not manager.is_enabled("echo")

        r = await client.get("/")
        assert r.status == 200 and "raspbpi" in await r.text()
    finally:
        await client.close()
        await manager.shutdown()


async def test_no_token_means_open(make_manager):
    manager, client = await make_client(make_manager, token="")
    try:
        assert (await client.get("/api/modules")).status == 200
    finally:
        await client.close()


async def test_wrong_codes_are_throttled(make_manager):
    from raspbpi.core import web as web_mod

    manager, client = await make_client(make_manager, token="k7m4p2")
    try:
        for _ in range(web_mod.MAX_FAILED_LOGINS):
            r = await client.get("/api/modules", headers={"Authorization": "Bearer guess"})
            assert r.status == 401
        r = await client.get("/api/modules", headers={"Authorization": "Bearer guess"})
        assert r.status == 429 and (await r.json())["retry_after"] > 0
        r = await client.get("/api/modules", headers={"Authorization": "Bearer k7m4p2"})
        assert r.status == 200  # the right code still works
    finally:
        await client.close()


async def test_open_warning_only_for_non_loopback_bind(make_manager, caplog):
    from raspbpi.core.web import is_loopback

    assert is_loopback("127.0.0.1") and is_loopback("localhost") and is_loopback("::1")
    assert not is_loopback("0.0.0.0") and not is_loopback("192.168.1.10")

    msg = "web.token is empty"
    for host, expect_warning in (("127.0.0.1", False), ("0.0.0.0", True)):
        caplog.clear()
        manager = make_manager({"echo": {"enabled": False}})
        server = WebServer(manager, {"token": "", "host": host, "port": 0})
        with caplog.at_level("WARNING", logger="raspbpi.web"):
            await server.start()
        try:
            warned = any(msg in r.getMessage() for r in caplog.records)
            assert warned is expect_warning, host
        finally:
            await server.stop()
