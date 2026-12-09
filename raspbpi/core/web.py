"""HTTP API + dashboard (aiohttp).

Endpoints (all JSON, token required when ``web.token`` is set):

    GET  /api/health                      liveness probe (no auth)
    GET  /metrics                         Prometheus text metrics (token required when set)
    GET  /api/modules                     list modules
    GET  /api/modules/{name}              one module
    POST /api/modules/{name}/start        start (remembered across reboots)
    POST /api/modules/{name}/stop         stop  (remembered across reboots)
    POST /api/modules/{name}/restart      restart (re-reads the config file)
    ANY  /api/m/{name}/{path}             module-specific endpoints
    GET  /api/logs?after=&level=&module=  recent log lines
    GET  /api/system                      host info
    POST /api/system/restart              restart the raspbpi service
    POST /api/system/reboot | shutdown    reboot / power off the Pi
    GET  /api/notifications               recent alerts
    POST /api/notifications               send your own alert {"title", "message", "priority"}
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from aiohttp import web

from .. import __version__
from .logbuffer import LOG_BUFFER
from .manager import ModuleError, ModuleManager, ModuleNotFound
from .metrics import CONTENT_TYPE as METRICS_CONTENT_TYPE
from .metrics import render_metrics
from .module import ApiError
from .system import PowerError, power, system_info

log = logging.getLogger("raspbpi.web")

STATIC_DIR = Path(__file__).resolve().parent.parent / "web"
NO_CACHE = {"Cache-Control": "no-cache"}
# Wrong codes allowed per device (IP) per window before it has to wait.
MAX_FAILED_LOGINS = 10
FAILED_LOGIN_WINDOW = 300.0


def is_loopback(host: str) -> bool:
    """True when ``host`` only accepts connections from this machine."""
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip().strip("[]")).is_loopback
    except ValueError:
        return False


def _json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=lambda d: json.dumps(d, default=str))


class WebServer:
    def __init__(
        self,
        manager: ModuleManager,
        config: dict[str, Any],
        on_restart: Callable[[], None] | None = None,
    ):
        self.manager = manager
        self.host = config.get("host", "0.0.0.0")
        self.port = int(config.get("port", 8080))
        self.token = str(config.get("token") or "")
        self.allow_power = bool(config.get("allow_power", True))
        self.hostname = str(config.get("hostname") or "") or None  # demo: fake name
        self.on_restart = on_restart
        self._runner: web.AppRunner | None = None
        self._failures: dict[str, deque[float]] = {}

    def build_app(self) -> web.Application:
        app = web.Application(middlewares=[self._errors, self._auth], client_max_size=16 * 1024**2)  # receipt photos
        app.router.add_get("/", self._index)
        app.router.add_get("/manifest.webmanifest", self._manifest)
        app.router.add_get("/sw.js", self._service_worker)
        app.router.add_static("/icons/", STATIC_DIR / "icons")
        app.router.add_get("/api/health", self._health)
        app.router.add_get("/metrics", self._metrics)
        app.router.add_get("/api/logs", self._logs)
        app.router.add_get("/api/system", self._system)
        app.router.add_post("/api/system/{action:restart|reboot|shutdown}", self._system_action)
        app.router.add_get("/api/notifications", self._alerts)
        app.router.add_post("/api/notifications", self._send_alert)
        app.router.add_get("/api/modules", self._list)
        app.router.add_get("/api/modules/{name}", self._one)
        app.router.add_post("/api/modules/{name}/{action:start|stop|restart}", self._action)
        app.router.add_route("*", "/api/m/{name}/{path:.*}", self._module_route)
        return app

    async def start(self) -> None:
        self._runner = web.AppRunner(self.build_app(), access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        log.info("Dashboard on http://%s:%d/", self.host, self.port)
        if not self.token and not is_loopback(self.host):
            log.warning("web.token is empty: the API is open to anyone on your network")

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------ middleware
    @web.middleware
    async def _auth(self, request: web.Request, handler: Any) -> web.StreamResponse:
        protected = request.path.startswith("/api/") or request.path == "/metrics"
        if self.token and protected and request.path != "/api/health":
            supplied = request.headers.get("Authorization", "")
            if supplied.lower().startswith("bearer "):
                supplied = supplied[7:]
            supplied = supplied.strip() or request.headers.get("X-Token", "")
            if not hmac.compare_digest(supplied.encode(), self.token.encode()):
                return self._failed_login(request)
        return await handler(request)

    def _failed_login(self, request: web.Request) -> web.Response:
        """Short codes are fine at home because guessing is throttled per device."""
        now = time.monotonic()
        ip = request.remote or "?"
        attempts = self._failures.setdefault(ip, deque())
        while attempts and now - attempts[0] > FAILED_LOGIN_WINDOW:
            attempts.popleft()
        if len(attempts) >= MAX_FAILED_LOGINS:
            wait = int(FAILED_LOGIN_WINDOW - (now - attempts[0])) + 1
            return _json({"error": "too many wrong codes", "retry_after": wait}, 429)
        attempts.append(now)
        if len(attempts) == MAX_FAILED_LOGINS:
            log.warning("%d wrong dashboard codes from %s; making it wait", MAX_FAILED_LOGINS, ip)
        if len(self._failures) > 1000:  # forget stale devices
            self._failures = {k: v for k, v in self._failures.items() if v and now - v[-1] < FAILED_LOGIN_WINDOW}
        return _json({"error": "unauthorized"}, 401)

    @web.middleware
    async def _errors(self, request: web.Request, handler: Any) -> web.StreamResponse:
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except ModuleNotFound as exc:
            return _json({"error": str(exc)}, 404)
        except ApiError as exc:
            return _json({"error": exc.message}, exc.status)
        except ModuleError as exc:
            return _json({"error": str(exc)}, 500)
        except (ValueError, TypeError, KeyError) as exc:
            return _json({"error": f"bad request: {exc}"}, 400)
        except Exception:  # noqa: BLE001
            log.exception("Unhandled error for %s %s", request.method, request.path)
            return _json({"error": "internal server error"}, 500)

    # -------------------------------------------------------------- handlers
    async def _index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC_DIR / "index.html", headers=NO_CACHE)

    async def _manifest(self, request: web.Request) -> web.StreamResponse:
        resp = web.FileResponse(STATIC_DIR / "manifest.webmanifest", headers=NO_CACHE)
        resp.content_type = "application/manifest+json"
        return resp

    async def _service_worker(self, request: web.Request) -> web.StreamResponse:
        resp = web.FileResponse(STATIC_DIR / "sw.js", headers=NO_CACHE)
        resp.content_type = "application/javascript"
        return resp

    async def _logs(self, request: web.Request) -> web.Response:
        q = request.query
        level = logging.getLevelName(q.get("level", "DEBUG").upper())
        module = q.get("module") or None
        records = LOG_BUFFER.get(
            after=int(q.get("after", 0)),
            limit=min(1000, int(q.get("limit", 200))),
            min_level=level if isinstance(level, int) else logging.NOTSET,
            logger_prefix=f"raspbpi.{module}" if module else None,
        )
        return _json({"logs": records, "last_id": LOG_BUFFER.last_id})

    async def _alerts(self, request: web.Request) -> web.Response:
        q = request.query
        return _json(
            {
                "alerts": self.manager.alerts.recent(
                    limit=min(100, int(q.get("limit", 50))),
                    since=float(q.get("since", 0)),
                    min_priority=int(q.get("min_priority", 1)),
                )
            }
        )

    async def _send_alert(self, request: web.Request) -> web.Response:
        body = await read_json(request)
        title = str(body.get("title") or "").strip()
        if not title:
            raise ApiError(400, "'title' is required")
        tags = body.get("tags") or []
        alert = self.manager.notify(
            title,
            str(body.get("message") or ""),
            source=str(body.get("source") or "api")[:40],
            kind="custom",
            priority=int(body.get("priority", 3)),
            tags=[str(t) for t in tags] if isinstance(tags, list) else [],
            view=body.get("view") if body.get("view") in ("home", "adblock", "music", "system", "logs") else None,
        )
        return _json(alert.to_dict())

    async def _system(self, request: web.Request) -> web.Response:
        return _json(system_info(self.allow_power, self.hostname))

    async def _system_action(self, request: web.Request) -> web.Response:
        action = request.match_info["action"]
        if action == "restart":
            if self.on_restart is None:
                raise ApiError(501, "restart not supported here")
            log.warning("Restart requested from the dashboard")
            # answer first, then shut down; systemd brings us back up
            loop = asyncio.get_running_loop()
            loop.call_later(0.5, self.on_restart)
            return _json({"ok": True, "message": "restarting, back in ~10 s"})
        if not self.allow_power:
            raise ApiError(403, "power control is disabled (web.allow_power: false)")
        log.warning("%s requested from the dashboard", action.capitalize())
        try:
            await power(action)
        except PowerError as exc:
            raise ApiError(500, str(exc)) from None
        return _json({"ok": True, "message": f"{action} in progress"})

    async def _metrics(self, request: web.Request) -> web.Response:
        return web.Response(text=render_metrics(self.manager), headers={"Content-Type": METRICS_CONTENT_TYPE})

    async def _health(self, request: web.Request) -> web.Response:
        return _json({"ok": True, "version": __version__})

    async def _list(self, request: web.Request) -> web.Response:
        return _json({"modules": self.manager.all_info()})

    async def _one(self, request: web.Request) -> web.Response:
        return _json(self.manager.info(request.match_info["name"]))

    async def _action(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        action = request.match_info["action"]
        if action == "start":
            await self.manager.start(name, persist=True)
        elif action == "stop":
            await self.manager.stop(name, persist=True)
        else:
            await self.manager.restart(name, persist=True)
        return _json(self.manager.info(name))

    async def _module_route(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        path = request.match_info["path"].strip("/")
        module = self.manager.get(name)
        routes = module.api_routes()
        method_ok = False
        for route in routes:
            if route.path.strip("/") != path:
                continue
            method_ok = True
            if route.method.upper() in (request.method, "*"):
                break
        else:
            if method_ok:
                raise ApiError(405, f"method {request.method} not allowed")
            raise ApiError(404, f"module {name!r} has no endpoint {path!r}")
        if not module.running:
            raise ApiError(409, f"module {name!r} is not running")
        result = await route.handler(request)
        if isinstance(result, web.StreamResponse):
            return result
        return _json({"ok": True} if result is None else result)


async def read_json(request: web.Request) -> dict[str, Any]:
    """Parse a JSON object body (empty body -> {})."""
    if not request.can_read_body:
        return {}
    try:
        data = await request.json()
    except ValueError:
        raise ApiError(400, "body must be JSON") from None
    if not isinstance(data, dict):
        raise ApiError(400, "body must be a JSON object")
    return data
