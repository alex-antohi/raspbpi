"""Prometheus-style metrics in the plain text exposition format (no extra dependency).

Served at ``GET /metrics``. Point a Prometheus scraper at it, or just ``curl`` it.
A metric whose source is not running (for example the DNS counters while
``adblock`` is stopped) is left out instead of being reported as zero.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from .. import __version__
from .module import ModuleState
from .system import STARTED

if TYPE_CHECKING:
    from .manager import ModuleManager

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.3f}".rstrip("0").rstrip(".")


class _Writer:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def metric(self, name: str, kind: str, help_text: str, samples: list[tuple[dict[str, str], float]]) -> None:
        if not samples:
            return
        self.lines.append(f"# HELP {name} {help_text}")
        self.lines.append(f"# TYPE {name} {kind}")
        for labels, value in samples:
            tag = "{" + ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items()) + "}" if labels else ""
            self.lines.append(f"{name}{tag} {_fmt(value)}")


def render_metrics(manager: ModuleManager) -> str:
    """Build the metrics page for the current state of ``manager``."""
    w = _Writer()
    w.metric("raspbpi_build_info", "gauge", "raspbpi version.", [({"version": __version__}, 1)])
    w.metric("raspbpi_uptime_seconds", "gauge", "Seconds since the raspbpi process started.", [({}, time.time() - STARTED)])

    # DNS counters come from the running adblock module.
    adblock = manager.entries.get("adblock")
    resolver = getattr(adblock.module, "resolver", None) if adblock else None
    if adblock and adblock.module.state is ModuleState.RUNNING and resolver is not None:
        counts = resolver.stats.counts
        w.metric("raspbpi_dns_queries_total", "counter", "DNS queries answered by the ad blocker.", [({}, counts["total"])])
        w.metric("raspbpi_dns_blocked_queries_total", "counter", "DNS queries the ad blocker blocked.", [({}, counts["blocked"])])

    # CPU temperature comes from the latest sysinfo sample.
    sysinfo = manager.entries.get("sysinfo")
    latest = getattr(sysinfo.module, "latest", None) if sysinfo else None
    if sysinfo and sysinfo.module.state is ModuleState.RUNNING and latest:
        temp = latest.get("cpu_temp_c")
        if temp is not None:
            w.metric("raspbpi_cpu_temperature_celsius", "gauge", "CPU temperature in degrees Celsius.", [({}, temp)])
        uptime_h = latest.get("system_uptime_h")
        if uptime_h is not None:
            w.metric("raspbpi_system_uptime_seconds", "gauge", "Seconds since the machine booted.", [({}, uptime_h * 3600)])

    names = sorted(manager.entries)
    w.metric(
        "raspbpi_module_restarts_total", "counter", "Automatic module restarts after a crash or failed start.",
        [({"module": n}, manager.entries[n].restarts) for n in names],
    )
    w.metric(
        "raspbpi_module_up", "gauge", "1 when the module is running, 0 otherwise.",
        [({"module": n}, 1 if manager.entries[n].module.state is ModuleState.RUNNING else 0) for n in names],
    )
    return "\n".join(w.lines) + "\n"
