"""Network-wide ad blocker: a filtering DNS server (Pi-hole style).

Point your router's DHCP "DNS server" setting at the Pi and every device on
the network gets ads/trackers blocked.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from ...core import ApiError, FatalModuleError, Module, Route
from ...core.alerts import DEFAULT, HIGH
from ...core.i18n import tr
from ...core.web import read_json
from .filters import Filter, normalize_domain
from .lists import ListStore
from .resolver import DNSCache, Resolver, Stats
from .server import DNSServer
from .upstream import UpstreamPool, parse_upstream

DEFAULT_BLOCKLISTS = [
    "https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts",
    "https://adguardteam.github.io/AdGuardSDNSFilter/Filters/filter.txt",
]


class AdBlockModule(Module):
    name = "adblock"
    description = "Network-wide ad blocking DNS server"
    default_config: dict[str, Any] = {
        "listen": ["0.0.0.0"],
        "port": 53,
        "upstreams": ["1.1.1.1", "9.9.9.9"],
        "upstream_timeout": 2.5,
        "conditional_forwarding": {},
        "blocking_mode": "null",
        "block_ttl": 60,
        "block_ipv4": "0.0.0.0",
        "block_ipv6": "::",
        "blocklists": DEFAULT_BLOCKLISTS,
        "update_interval_hours": 24,
        "allowlist": [],
        "denylist": [],
        "regex_allowlist": [],
        "regex_denylist": [],
        "local_records": {},
        "cache_size": 10000,
        "cache_min_ttl": 0,
        "cache_max_ttl": 86400,
        "query_log": True,
        "query_log_size": 1000,
    }

    DNS_WATCH_INTERVAL = 60.0

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._dns_down = False
        self._dns_counts: tuple[int, int] | None = None
        self.resolver: Resolver | None = None
        self.server: DNSServer | None = None
        self.store: ListStore | None = None
        self.pools: list[UpstreamPool] = []
        self._blocklist = None
        self._exceptions = None
        self._update_lock = asyncio.Lock()
        self._last_build: float | None = None
        self._updating = False

    # ----------------------------------------------------------- lifecycle
    async def on_start(self) -> None:
        cfg = self.config
        try:
            pool = UpstreamPool(
                [parse_upstream(u) for u in cfg["upstreams"]], timeout=float(cfg["upstream_timeout"])
            )
            self.pools = [pool]
            conditional = {}
            for domain, upstream in (cfg.get("conditional_forwarding") or {}).items():
                specs = upstream if isinstance(upstream, list) else [upstream]
                cpool = UpstreamPool([parse_upstream(u) for u in specs], timeout=float(cfg["upstream_timeout"]))
                conditional[str(domain)] = cpool
                self.pools.append(cpool)
            self.resolver = Resolver(
                pool=pool,
                cache=DNSCache(
                    max_size=int(cfg["cache_size"]),
                    min_ttl=int(cfg["cache_min_ttl"]),
                    max_ttl=int(cfg["cache_max_ttl"]),
                ),
                stats=Stats(
                    log_size=int(cfg["query_log_size"]) if cfg["query_log"] else 0,
                    track_domains=bool(cfg["query_log"]),
                ),
                blocking_mode=str(cfg["blocking_mode"]),
                block_ttl=int(cfg["block_ttl"]),
                block_ipv4=str(cfg["block_ipv4"]),
                block_ipv6=str(cfg["block_ipv6"]),
                local_records=cfg.get("local_records") or {},
                conditional=conditional,
            )
            self._apply_filter()  # user lists apply immediately
        except (ValueError, TypeError, KeyError) as exc:
            raise FatalModuleError(f"invalid adblock config: {exc}") from exc

        listen = cfg["listen"] if isinstance(cfg["listen"], list) else [cfg["listen"]]
        self.server = DNSServer(self.resolver.handle, [str(a) for a in listen], int(cfg["port"]))
        try:
            await self.server.start()
        except PermissionError as exc:
            raise FatalModuleError(
                f"cannot bind port {cfg['port']}: permission denied. Run via the systemd unit "
                "(CAP_NET_BIND_SERVICE) or as root."
            ) from exc
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                raise OSError(
                    exc.errno,
                    f"port {cfg['port']} already in use - another DNS server running? "
                    "(systemd-resolved, dnsmasq, pihole...)",
                ) from exc
            raise
        self.log.info("DNS listening on %s, upstreams: %s", ", ".join(self.server.bound), ", ".join(cfg["upstreams"]))

        # Serve DNS right away; load cached lists and update in the background.
        self.store = ListStore([str(s) for s in cfg["blocklists"]], self.data_dir / "lists")
        self.create_task(self._list_updater(), name="list-updater")
        self._dns_down, self._dns_counts = False, None
        self.create_task(self._dns_watch(), name="dns-watch", critical=False)

    # ------------------------------------------------------- upstream health
    async def _dns_watch(self) -> None:
        while True:
            await asyncio.sleep(self.DNS_WATCH_INTERVAL)
            if self.pools:
                self.check_dns_health()

    def check_dns_health(self) -> None:
        """Alert when every upstream stops answering (usually: internet down)."""
        main = self.pools[0]
        counts = (sum(u.ok for u in main.upstreams), sum(u.failed for u in main.upstreams))
        previous, self._dns_counts = self._dns_counts, counts
        if previous is None:
            return
        ok, failed = counts[0] - previous[0], counts[1] - previous[1]
        if not self._dns_down and failed >= 3 and ok == 0:
            self._dns_down = True
            errors = "; ".join(f"{u.spec}: {u.last_error}" for u in main.upstreams if u.last_error)
            self.notify(
                tr("Internet/DNS looks down"),
                tr("None of the upstream DNS servers answered in the last minute ({errors}). "
                   "Devices on your network can't open websites until it's back.", errors=errors or tr("no answer")),
                kind="dns", priority=HIGH, tags=("rotating_light",), view="adblock",
            )
        elif self._dns_down and ok > 0:
            self._dns_down = False
            self.notify(tr("DNS is working again"), tr("Upstream DNS servers are answering again."),
                        kind="dns", priority=DEFAULT, tags=("white_check_mark",), view="adblock")

    async def on_stop(self) -> None:
        if self.server is not None:
            await self.server.stop()
        for pool in self.pools:
            await pool.close()
        self.server = None
        self.pools = []
        # Keep resolver/store around until next start so nothing dangles,
        # but drop the big domain sets.
        self._blocklist = self._exceptions = None
        self.resolver = None

    # --------------------------------------------------------- blocklists
    @property
    def _custom_file(self) -> Path:
        return self.data_dir / "custom.json"

    def _load_custom(self) -> dict[str, list[str]]:
        try:
            data = json.loads(self._custom_file.read_text())
            return {"allow": list(data.get("allow", [])), "deny": list(data.get("deny", []))}
        except (OSError, ValueError, AttributeError):
            return {"allow": [], "deny": []}

    def _save_custom(self, custom: dict[str, list[str]]) -> None:
        tmp = self._custom_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(custom, indent=2))
        os.replace(tmp, self._custom_file)

    def _apply_filter(self) -> None:
        cfg = self.config
        custom = self._load_custom()
        assert self.resolver is not None
        self.resolver.filter = Filter(
            blocklist=self._blocklist,
            exceptions=self._exceptions,
            allow=[*cfg["allowlist"], *custom["allow"]],
            deny=[*cfg["denylist"], *custom["deny"]],
            regex_allow=cfg["regex_allowlist"],
            regex_deny=cfg["regex_denylist"],
        )

    async def _rebuild(self) -> None:
        assert self.store is not None
        started = time.monotonic()
        blocklist, exceptions = await asyncio.to_thread(self.store.build)
        if self.resolver is None:  # stopped meanwhile
            return
        self._blocklist, self._exceptions = blocklist, exceptions
        self._apply_filter()
        self._last_build = time.time()
        for source in self.store.sources:
            source.save_meta()
        self.log.info(
            "Blocking %d domains from %d list(s) (parsed in %.1fs)",
            len(blocklist),
            len(self.store.sources),
            time.monotonic() - started,
        )

    async def update_lists(self, force: bool = False) -> bool:
        assert self.store is not None
        async with self._update_lock:
            self._updating = True
            try:
                changed = await self.store.refresh(force=force)
                if changed or force or self._last_build is None:
                    await self._rebuild()
                return changed
            finally:
                self._updating = False

    async def _list_updater(self) -> None:
        assert self.store is not None
        await self._rebuild()  # from the on-disk cache, instantly useful
        interval = max(1.0, float(self.config["update_interval_hours"])) * 3600
        while True:
            wait = self.store.last_checked + interval - time.time()
            if wait > 0:
                await asyncio.sleep(min(wait, interval))
                continue
            try:
                await self.update_lists()
            except Exception:  # noqa: BLE001 - never let updates kill DNS
                self.log.exception("Blocklist update failed")
            if self.store.last_checked + interval <= time.time():
                await asyncio.sleep(min(interval, 3600))  # downloads failing: retry hourly

    # -------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        r, s = self.resolver, self.server
        if r is None or s is None:
            return {}
        snap = r.stats.snapshot(top=0)
        out: dict[str, Any] = {
            "listening": s.bound,
            "blocking": "paused" if r.paused else "enabled",
            "domains_blocked": len(self._blocklist) if self._blocklist is not None else 0,
            "queries": snap["total"],
            "blocked": snap["blocked"],
            "blocked_percent": snap["blocked_percent"],
            "cache_entries": len(r.cache),
            "lists_updated": self._last_build,
        }
        if r.paused:
            out["paused_until"] = r.paused_until
        if self._updating:
            out["updating"] = True
        return out

    # ----------------------------------------------------------------- API
    def api_routes(self) -> list[Route]:
        return [
            Route("GET", "stats", self._api_stats, "Counters, top domains/clients, hourly graph"),
            Route("GET", "log", self._api_log, "Recent queries (?limit=&status=blocked&search=)"),
            Route("GET", "check", self._api_check, "Would ?domain= be blocked, and by which rule"),
            Route("GET", "lists", self._api_lists, "Blocklist sources and their state"),
            Route("POST", "lists/update", self._api_update, "Re-download blocklists now"),
            Route("GET", "custom", self._api_custom, "Your runtime allow/deny entries"),
            Route("POST", "allow", self._api_allow, '{"domain": ..., "remove": false}'),
            Route("POST", "deny", self._api_deny, '{"domain": ..., "remove": false}'),
            Route("POST", "pause", self._api_pause, 'Disable blocking: {"minutes": 5} (0 = until resumed)'),
            Route("POST", "resume", self._api_resume, "Re-enable blocking"),
            Route("POST", "cache/flush", self._api_flush, "Empty the DNS cache"),
        ]

    async def _api_stats(self, request: web.Request) -> dict[str, Any]:
        assert self.resolver and self.server
        top = min(100, int(request.query.get("top", 10)))
        return {
            **self.resolver.stats.snapshot(top=top),
            "cache": {"entries": len(self.resolver.cache), "hits": self.resolver.cache.hits, "misses": self.resolver.cache.misses},
            "upstreams": [i for p in self.pools for i in p.info()],
            "dropped": self.server.dropped,
        }

    async def _api_log(self, request: web.Request) -> dict[str, Any]:
        assert self.resolver
        limit = min(1000, int(request.query.get("limit", 100)))
        return {
            "queries": self.resolver.stats.recent(
                limit, request.query.get("status") or None, request.query.get("search") or None
            )
        }

    async def _api_check(self, request: web.Request) -> dict[str, Any]:
        assert self.resolver
        domain = normalize_domain(request.query.get("domain", ""))
        if not domain:
            raise ApiError(400, "pass a valid ?domain=")
        verdict = self.resolver.filter.check(domain)
        return {
            "domain": domain,
            "blocked": verdict.blocked and not self.resolver.paused,
            "rule": verdict.rule,
            "source": verdict.source,
            "paused": self.resolver.paused,
        }

    async def _api_lists(self, request: web.Request) -> dict[str, Any]:
        assert self.store
        return {"lists": self.store.info(), "updating": self._updating, "last_build": self._last_build}

    async def _api_update(self, request: web.Request) -> dict[str, Any]:
        if self._updating:
            raise ApiError(409, "an update is already running")
        self.create_task(self.update_lists(force=True), name="manual-update", critical=False)
        return {"ok": True, "message": "update started"}

    async def _api_custom(self, request: web.Request) -> dict[str, Any]:
        return self._load_custom()

    async def _edit_custom(self, request: web.Request, kind: str) -> dict[str, Any]:
        body = await read_json(request)
        domain = normalize_domain(str(body.get("domain", "")))
        if not domain:
            raise ApiError(400, "invalid or missing 'domain'")
        custom = self._load_custom()
        other = "deny" if kind == "allow" else "allow"
        if body.get("remove"):
            custom[kind] = [d for d in custom[kind] if d != domain]
        else:
            if domain not in custom[kind]:
                custom[kind].append(domain)
            custom[other] = [d for d in custom[other] if d != domain]
        self._save_custom(custom)
        self._apply_filter()
        assert self.resolver
        self.resolver.cache.clear()
        return custom

    async def _api_allow(self, request: web.Request) -> dict[str, Any]:
        return await self._edit_custom(request, "allow")

    async def _api_deny(self, request: web.Request) -> dict[str, Any]:
        return await self._edit_custom(request, "deny")

    async def _api_pause(self, request: web.Request) -> dict[str, Any]:
        assert self.resolver
        body = await read_json(request)
        minutes = float(body.get("minutes", 5))
        self.resolver.paused_until = time.time() + (minutes * 60 if minutes > 0 else 10 * 365 * 86400)
        self.log.info("Blocking paused %s", f"for {minutes:g} min" if minutes > 0 else "until resumed")
        return {"paused_until": self.resolver.paused_until}

    async def _api_resume(self, request: web.Request) -> dict[str, Any]:
        assert self.resolver
        self.resolver.paused_until = 0.0
        self.log.info("Blocking resumed")
        return {"blocking": "enabled"}

    async def _api_flush(self, request: web.Request) -> dict[str, Any]:
        assert self.resolver
        n = len(self.resolver.cache)
        self.resolver.cache.clear()
        return {"flushed": n}
