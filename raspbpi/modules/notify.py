"""Push alerts to your phone with ntfy (https://ntfy.sh).

Install the free "ntfy" app on Android, subscribe to your topic, and you get a
notification when a module crashes, the Pi overheats, the power supply is too
weak, the internet/DNS goes down, or the Pi restarts unexpectedly.

The topic name works like a password on the public ntfy.sh server: anyone who
knows it can read your alerts, so keep it long and random (install.sh does).
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from typing import Any

import aiohttp
from aiohttp import web

from ..core import FatalModuleError, Module, NotConfiguredError, Route
from ..core.alerts import Alert
from ..core.i18n import tr
from ..core.net import lan_addresses

TOPIC_RE = re.compile(r"^[-_A-Za-z0-9]{1,64}$")
PLACEHOLDERS = {"", "GENERATED-TOPIC", "CHANGE-ME", "mytopic"}
MAX_PENDING = 100


class NtfyError(Exception):
    def __init__(self, message: str, retry: bool = True):
        super().__init__(message)
        self.retry = retry


class NotifyModule(Module):
    name = "notify"
    description = "Push alerts to your phone (ntfy app)"
    RETRY_BASE = 5.0  # seconds; doubles per failed attempt, max 5 min
    default_config: dict[str, Any] = {
        "server": "https://ntfy.sh",
        "topic": "",
        "token": "",  # for protected topics / your own ntfy server
        "min_priority": 2,  # 1 min, 2 low (silent), 3 default, 4 high, 5 urgent
        "repeat_minutes": 30,  # the same alert is pushed at most once per N minutes
        "max_per_hour": 20,
        "retry_minutes": 60,  # keep trying this long when the internet is down
        "click_url": "",  # opened when you tap a notification; default http://<pi-ip>:<web port>
        "events": {
            "module_failed": True,
            "module_recovered": True,
            "startup": True,
            "health": True,
            "dns": True,
            "custom": True,
        },
    }

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._session: aiohttp.ClientSession | None = None
        self._pending: deque[Alert] = deque()
        self._wake = asyncio.Event()
        self._recent: dict[tuple[str, str], float] = {}
        self._pushed: deque[float] = deque()
        self._rate_warned = False
        self.stats = {"sent": 0, "failed_attempts": 0, "suppressed": 0, "dropped": 0}
        self.last_error: str | None = None
        self.last_sent_at: float | None = None

    # ----------------------------------------------------------- lifecycle
    async def on_start(self) -> None:
        cfg = self.config
        self.topic = str(cfg["topic"] or "").strip()
        if self.topic in PLACEHOLDERS or not TOPIC_RE.match(self.topic):
            raise NotConfiguredError(
                "set modules.notify.topic to a long, hard-to-guess name "
                "(letters, digits, - and _), e.g. raspbpi-7f3k9q2m8x1v"
            )
        self.server = str(cfg["server"]).rstrip("/")
        if not self.server.startswith(("http://", "https://")):
            raise FatalModuleError(f"modules.notify.server must be an http(s) URL, got {self.server!r}")
        self.click_base = str(cfg["click_url"] or "").rstrip("/") or self._default_click_url()
        self._pending.clear()
        self._recent.clear()
        self._session = aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=20))
        self.manager.alerts.add_listener(self._on_alert)
        self.create_task(self._sender(), name="sender")
        self.log.info("Pushing alerts to %s/%s", self.server, self.topic[:4] + "…")

    async def on_stop(self) -> None:
        self.manager.alerts.remove_listener(self._on_alert)
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _default_click_url(self) -> str:
        web_cfg = self.manager.config.get("web", {})
        if not web_cfg.get("enabled", True):
            return ""
        host = str(web_cfg.get("host", "0.0.0.0"))
        ip = (lan_addresses() or [None])[0] if host in ("0.0.0.0", "::", "") else host
        if not ip:
            return ""
        if ":" in ip:
            ip = f"[{ip}]"
        return f"http://{ip}:{web_cfg.get('port', 8080)}"

    # ------------------------------------------------------------- queueing
    def _on_alert(self, alert: Alert) -> None:
        cfg = self.config
        now = time.time()
        if alert.kind != "test":
            if not (cfg["events"] or {}).get(alert.kind, True):
                return
            if alert.priority < int(cfg["min_priority"]):
                return
            key = (alert.source, alert.title)
            last = self._recent.get(key)
            if last is not None and now - last < float(cfg["repeat_minutes"]) * 60:
                self.stats["suppressed"] += 1
                return
            while self._pushed and now - self._pushed[0] > 3600:
                self._pushed.popleft()
            if len(self._pushed) >= int(cfg["max_per_hour"]):
                self.stats["suppressed"] += 1
                if not self._rate_warned:
                    self._rate_warned = True
                    self.log.warning("More than %s alerts this hour; holding back the rest", cfg["max_per_hour"])
                return
            self._rate_warned = False
            self._recent[key] = now
            if len(self._recent) > 500:
                cutoff = now - float(cfg["repeat_minutes"]) * 60
                self._recent = {k: t for k, t in self._recent.items() if t >= cutoff}
        self._pushed.append(now)
        self._pending.append(alert)
        while len(self._pending) > MAX_PENDING:
            self._pending.popleft()
            self.stats["dropped"] += 1
        self._wake.set()

    async def _sender(self) -> None:
        attempt = 0
        while True:
            while not self._pending:
                self._wake.clear()
                await self._wake.wait()
            alert = self._pending[0]
            if time.time() - alert.time > float(self.config["retry_minutes"]) * 60:
                self._pending.popleft()
                self.stats["dropped"] += 1
                self.log.warning("Gave up delivering alert %r after %s min", alert.title, self.config["retry_minutes"])
                continue
            try:
                await self._publish(alert)
            except (aiohttp.ClientError, TimeoutError, OSError, NtfyError) as exc:
                self.stats["failed_attempts"] += 1
                self.last_error = str(exc) or type(exc).__name__
                if isinstance(exc, NtfyError) and not exc.retry:
                    self._pending.popleft()
                    self.stats["dropped"] += 1
                    self.log.error("ntfy rejected alert %r: %s", alert.title, self.last_error)
                    continue
                delay = min(300.0, self.RETRY_BASE * 2**attempt)
                (self.log.warning if attempt == 0 else self.log.debug)(
                    "Can't reach ntfy (%s); retrying in %.0fs", self.last_error, delay
                )
                attempt += 1
                await asyncio.sleep(delay)
                continue
            self._pending.popleft()
            attempt = 0
            self.stats["sent"] += 1
            self.last_sent_at = time.time()
            self.last_error = None

    async def _publish(self, alert: Alert) -> None:
        assert self._session is not None
        message = alert.message or alert.title
        if time.time() - alert.time > 120:  # delivered late (e.g. internet was down)
            message = f"(at {time.strftime('%H:%M', time.localtime(alert.time))}) {message}"
        payload: dict[str, Any] = {
            "topic": self.topic,
            "title": alert.title,
            "message": message,
            "priority": alert.priority,
        }
        if alert.tags:
            payload["tags"] = list(alert.tags)
        if self.click_base:
            payload["click"] = f"{self.click_base}/#{alert.view or 'home'}"
        headers = {}
        token = str(self.config.get("token") or "")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        async with self._session.post(self.server + "/", json=payload, headers=headers) as resp:
            if resp.status == 429 or resp.status >= 500:
                raise NtfyError(f"ntfy server answered HTTP {resp.status}")
            if resp.status >= 400:
                text = (await resp.text())[:200]
                raise NtfyError(f"HTTP {resp.status}: {text}", retry=False)

    # -------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "topic": self.topic,
            "subscribe_url": f"{self.server}/{self.topic}",
            "sent": self.stats["sent"],
            "pending": len(self._pending),
            "suppressed": self.stats["suppressed"],
            "last_sent_at": self.last_sent_at,
            "last_error": self.last_error,
            "click_url": self.click_base or None,
        }

    def api_routes(self) -> list[Route]:
        return [Route("POST", "test", self._api_test, "Send a test notification")]

    async def _api_test(self, request: web.Request) -> dict[str, Any]:
        self.notify(
            tr("Test from raspbpi"),
            tr("Notifications work! Tap to open the dashboard."),
            kind="test",
            priority=3,
            tags=("tada",),
            view="system",
        )
        return {"ok": True, "message": tr("test notification sent")}
