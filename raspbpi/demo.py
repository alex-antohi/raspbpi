"""Demo mode: run the dashboard on any laptop, with fake data and no Pi hardware.

Start it with ``raspbpi serve --demo`` (or ``RASPBPI_DEMO=1 raspbpi serve``).

What changes in demo mode:

* ``sysinfo`` shows made-up sensors (temperature, CPU, memory, disk).
* ``adblock`` shows a made-up query log and blocked counts. It opens no DNS
  port and downloads nothing, so it needs no root and never touches your network.
* ``groceries`` runs as usual (it needs no ports and no hardware).
* Every other module (Discord music bot, ntfy alerts, Tidy Nook, plugins) is off.
* The dashboard listens on 127.0.0.1 only, has no code, and the power buttons are off.
"""

from __future__ import annotations

import asyncio
import math
import os
import random
import time
from typing import Any

from .core.config import DEFAULT_CONFIG, deep_merge
from .core.manager import ModuleManager
from .modules.adblock import AdBlockModule
from .modules.adblock.filters import DomainSet
from .modules.adblock.resolver import DNSCache, Resolver, Stats
from .modules.adblock.upstream import UpstreamPool, parse_upstream
from .modules.sysinfo import SysInfoModule

#: Modules that keep running in demo mode (the rest need a Pi, a network or an account).
DEMO_MODULES = ("adblock", "sysinfo", "groceries")

TRUE_VALUES = ("1", "true", "yes", "on")


def demo_requested(flag: bool = False) -> bool:
    """True when ``--demo`` was given or ``RASPBPI_DEMO`` is set to 1/true/yes/on."""
    return flag or os.environ.get("RASPBPI_DEMO", "").strip().lower() in TRUE_VALUES


def demo_config(data_dir: str, port: int | None = None) -> dict[str, Any]:
    """Default config, made safe for a laptop: local only, no code, no power buttons."""
    web: dict[str, Any] = {"host": "127.0.0.1", "token": "", "allow_power": False, "hostname": "raspberrypi"}
    if port is not None:
        web["port"] = port
    return deep_merge(
        DEFAULT_CONFIG,
        {
            "server": {"data_dir": data_dir, "language": "en", "plugin_dirs": []},
            "web": web,
            "modules": {},
        },
    )


def apply_demo(manager: ModuleManager) -> None:
    """Turn the discovered modules into their demo versions (call after ``discover()``)."""
    for name in manager.entries:
        if name not in DEMO_MODULES:
            manager.config["modules"][name] = {"enabled": False}
    for name in DEMO_MODULES:
        manager.config["modules"].setdefault(name, {})["enabled"] = True
    if "sysinfo" in manager.entries:
        manager.add_module(DemoSysInfoModule)
    if "adblock" in manager.entries:
        manager.add_module(DemoAdBlockModule)


# --------------------------------------------------------------- sysinfo
class DemoSysInfoModule(SysInfoModule):
    """``sysinfo`` with fake sensors that drift slowly, like a Pi doing light work."""

    description = "Raspberry Pi health (demo: made-up numbers)"

    def _fake(self, when: float) -> dict[str, Any]:
        rng = random.Random(int(when // 10))
        temp = 52 + 7 * math.sin(when / 600) + rng.uniform(-1, 1)
        cpu = max(1.0, 14 + 9 * math.sin(when / 240) + rng.uniform(-3, 3))
        mem_total = 906
        return {
            "time": when,
            "model": "Raspberry Pi 3 Model B Rev 1.2 (demo)",
            "cpu_temp_c": round(temp, 1),
            "cpu_percent": round(cpu, 1),
            "load": [round(cpu / 100 * 4 * f, 2) for f in (1.0, 0.9, 0.8)],
            "mem_total_mb": mem_total,
            "mem_available_mb": round(mem_total * (0.55 + 0.04 * math.sin(when / 900))),
            "disk_total_gb": 29.0,
            "disk_free_gb": 21.4,
            "system_uptime_h": round((when - self._demo_boot) / 3600, 1),
            "throttled": {"raw": "0x0", "flags": []},
        }

    async def on_start(self) -> None:
        self._demo_boot = time.time() - 3 * 86400 - 5 * 3600  # "booted 3 days ago"
        await super().on_start()
        now = time.time()
        interval = float(self.config["interval"])
        for i in range(self.history.maxlen or 0, 0, -1):  # a full chart from the first second
            s = self._fake(now - i * interval)
            self.history.append({"t": s["time"], "temp": s["cpu_temp_c"], "cpu": s["cpu_percent"]})

    def _sample(self) -> dict[str, Any]:
        if not hasattr(self, "_demo_boot"):
            self._demo_boot = time.time() - 3 * 86400
        return self._fake(time.time())


# --------------------------------------------------------------- adblock
ALLOWED_DOMAINS = [
    ("github.com", 9), ("www.youtube.com", 8), ("i.ytimg.com", 6), ("api.spotify.com", 5),
    ("cdn.jsdelivr.net", 4), ("www.wikipedia.org", 4), ("time.cloudflare.com", 3),
    ("connectivitycheck.gstatic.com", 5), ("discord.com", 4), ("pypi.org", 2), ("example.org", 1),
]
BLOCKED_DOMAINS = [
    ("doubleclick.net", 9), ("googleadservices.com", 6), ("ads.example-tracker.test", 5),
    ("graph.facebook.com", 4), ("app-measurement.com", 6), ("scorecardresearch.com", 3),
    ("adservice.google.com", 5), ("telemetry.example-vendor.test", 4), ("analytics.example-ads.test", 3),
]
CLIENTS = [("192.168.1.20", 5), ("192.168.1.21", 4), ("192.168.1.35", 3), ("192.168.1.50", 2), ("192.168.1.61", 1)]
QTYPES = [("A", 70), ("AAAA", 25), ("HTTPS", 5)]
DEMO_BLOCKLIST_SIZE = 25_000


def _pick(rng: random.Random, weighted: list[tuple[str, int]]) -> str:
    return rng.choices([w[0] for w in weighted], weights=[w[1] for w in weighted])[0]


def _demo_blocklist() -> DomainSet:
    domains = {d for d, _ in BLOCKED_DOMAINS}
    domains.update(f"t{i}.demo-ads.test" for i in range(DEMO_BLOCKLIST_SIZE))
    return DomainSet(domains)


class _FakeServer:
    """Stands in for the DNS socket server: demo mode listens on nothing."""

    addresses: list[str] = []
    dropped = 0

    @property
    def bound(self) -> list[str]:
        return ["demo (no DNS port opened)"]

    async def stop(self) -> None:
        pass


class _FakeStore:
    """Stands in for the blocklist downloader: no downloads in demo mode."""

    last_checked = 0.0
    sources: list[Any] = []

    def info(self) -> list[dict[str, Any]]:
        now = time.time()
        return [
            {"source": "https://lists.example.test/hosts", "domains": DEMO_BLOCKLIST_SIZE - 5000, "updated_at": now - 7200,
             "checked_at": now - 600, "error": None, "etag": None, "last_modified": None, "cached": True},
            {"source": "https://lists.example.test/filter.txt", "domains": 5000 + len(BLOCKED_DOMAINS), "updated_at": now - 7200,
             "checked_at": now - 600, "error": None, "etag": None, "last_modified": None, "cached": True},
        ]


class DemoAdBlockModule(AdBlockModule):
    """``adblock`` with a made-up query history that keeps growing while it runs."""

    description = "Network-wide ad blocking DNS server (demo: made-up queries)"

    async def on_start(self) -> None:
        cfg = self.config
        rng = random.Random(7)
        pool = UpstreamPool([parse_upstream(u) for u in cfg["upstreams"]], timeout=float(cfg["upstream_timeout"]))
        for i, upstream in enumerate(pool.upstreams):
            upstream.ok, upstream.avg_ms = 4200 - i * 3000, 18.0 + i * 9
        self.pools = [pool]
        self.resolver = Resolver(
            pool=pool,
            cache=DNSCache(max_size=int(cfg["cache_size"])),
            stats=Stats(log_size=int(cfg["query_log_size"]), track_domains=True),
            local_records=cfg.get("local_records") or {},
        )
        self._blocklist = _demo_blocklist()
        self._exceptions = DomainSet()
        self._apply_filter()
        self._seed_stats(self.resolver.stats, rng)
        self.server = _FakeServer()  # type: ignore[assignment]
        self.store = _FakeStore()  # type: ignore[assignment]
        self._last_build = time.time() - 7200
        self._dns_down, self._dns_counts = False, None
        self.create_task(self._simulate_traffic(rng), name="demo-traffic")

    def _seed_stats(self, stats: Stats, rng: random.Random) -> None:
        """Fill 24 hours of counters, the top lists and a recent query log."""
        now = time.time()
        this_hour = int(now // 3600)
        for h in range(this_hour - 23, this_hour + 1):
            busy = 0.5 + 0.5 * math.sin((h % 24 - 8) / 24 * 2 * math.pi)  # quiet at night, busy in the evening
            total = int(120 + 380 * busy + rng.uniform(-20, 20))
            blocked = int(total * rng.uniform(0.18, 0.3))
            stats.hourly[h] = [total, blocked]
        total = sum(t for t, _ in stats.hourly.values())
        blocked = sum(b for _, b in stats.hourly.values())
        cached = int((total - blocked) * 0.45)
        stats.counts.update({"total": total, "blocked": blocked, "cached": cached, "forwarded": total - blocked - cached})
        for name, weight in ALLOWED_DOMAINS:
            stats.top_queried[name] = weight * total // 120
        for name, weight in BLOCKED_DOMAINS:
            stats.top_blocked[name] = weight * blocked // 50
        for name, weight in CLIENTS:
            stats.clients[name] = weight * total // 15
        for name, weight in QTYPES:
            stats.qtypes[name] = weight * total // 100
        for i in range(300):  # the "Recent queries" table
            q = self._fake_query(rng)
            stats.log.append({"time": round(now - (300 - i) * 7, 3), "client": q[0], "name": q[1], "type": q[2],
                              "status": q[3], "ms": round(q[5], 1), "rule": q[4], "upstream": q[6]})

    def _fake_query(self, rng: random.Random) -> tuple[Any, ...]:
        """(client, name, type, status, rule, ms, upstream) for one made-up query."""
        client, qtype = _pick(rng, CLIENTS), _pick(rng, QTYPES)
        if rng.random() < 0.24:
            return client, _pick(rng, BLOCKED_DOMAINS), qtype, "blocked", "blocklist", rng.uniform(0.2, 1.5), None
        if rng.random() < 0.45:
            return client, _pick(rng, ALLOWED_DOMAINS), qtype, "cached", None, rng.uniform(0.2, 1.5), None
        return client, _pick(rng, ALLOWED_DOMAINS), qtype, "forwarded", None, rng.uniform(12, 60), self.config["upstreams"][0]

    async def _simulate_traffic(self, rng: random.Random) -> None:
        while True:
            await asyncio.sleep(rng.uniform(0.4, 2.5))
            if self.resolver is not None:
                for _ in range(rng.randint(1, 3)):
                    client, name, qtype, status, rule, ms, upstream = self._fake_query(rng)
                    self.resolver.stats.record(client, name, qtype, status, ms, rule, upstream)

    async def update_lists(self, force: bool = False) -> bool:
        self._last_build = time.time()
        return False


__all__ = ["DEMO_MODULES", "DemoAdBlockModule", "DemoSysInfoModule", "apply_demo", "demo_config", "demo_requested"]
