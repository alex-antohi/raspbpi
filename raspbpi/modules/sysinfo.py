"""Raspberry Pi health monitor - also the simplest example of a module.

Copy this file as a starting point for your own module.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Any

from aiohttp import web

from ..core import Module, Route
from ..core.alerts import HIGH
from ..core.i18n import tr

THROTTLE_BITS = {
    0: "under-voltage now",
    1: "ARM frequency capped now",
    2: "throttled now",
    3: "soft temperature limit now",
    16: "under-voltage occurred",
    17: "frequency capping occurred",
    18: "throttling occurred",
    19: "soft temperature limit occurred",
}


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _cpu_temp() -> float | None:
    raw = _read("/sys/class/thermal/thermal_zone0/temp")
    return round(int(raw) / 1000, 1) if raw and raw.lstrip("-").isdigit() else None


def _meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key] = int(parts[0]) * 1024
    return out


def _throttled() -> dict[str, Any] | None:
    if not shutil.which("vcgencmd"):
        return None
    try:
        res = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5)
        value = int(res.stdout.strip().split("=")[1], 16)
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None
    return {"raw": hex(value), "flags": [label for bit, label in THROTTLE_BITS.items() if value & (1 << bit)]}


def _cpu_times() -> tuple[int, int] | None:
    line = (_read("/proc/stat") or "").splitlines()[:1]
    if not line:
        return None
    values = [int(v) for v in line[0].split()[1:]]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


class SysInfoModule(Module):
    name = "sysinfo"
    description = "Raspberry Pi health: temperature, CPU, memory, disk, power"
    default_config = {
        "interval": 30,
        "history": 120,
        # alerts (pushed to your phone by the notify module)
        "temp_warning": 75,  # °C
        "disk_warning_gb": 1.0,  # free space on /
        "mem_warning_mb": 50,  # available memory
    }

    async def on_start(self) -> None:
        self.latest: dict[str, Any] = {}
        self.history: deque[dict[str, Any]] = deque(maxlen=int(self.config["history"]))
        self._prev_cpu = _cpu_times()
        self._active: set[str] = set()  # alerts currently raised (to avoid repeats)
        self.latest = await asyncio.to_thread(self._sample)
        self.check_alerts(self.latest)
        self.create_task(self._sampler(), name="sampler")

    async def _sampler(self) -> None:
        while True:
            await asyncio.sleep(float(self.config["interval"]))
            self.latest = await asyncio.to_thread(self._sample)
            self.history.append({"t": self.latest["time"], "temp": self.latest["cpu_temp_c"], "cpu": self.latest["cpu_percent"]})
            self.check_alerts(self.latest)

    def _raise(self, key: str, active: bool, clear: bool, title: str, message: str, tags: tuple[str, ...]) -> None:
        """Alert once when ``active`` becomes true; re-arm once ``clear`` is true."""
        if active and key not in self._active:
            self._active.add(key)
            self.notify(title, message, kind="health", priority=HIGH, tags=tags, view="system")
        elif clear:
            self._active.discard(key)

    def check_alerts(self, s: dict[str, Any]) -> None:
        cfg = self.config
        temp = s.get("cpu_temp_c")
        if temp is not None:
            limit = float(cfg["temp_warning"])
            self._raise(
                "temp", temp >= limit, temp < limit - 5,
                tr("Pi is hot: {temp} °C", temp=f"{temp:.0f}"),
                tr("Above your {limit} °C limit. Check airflow or add a heatsink; the Pi slows itself down at 80-85 °C.", limit=f"{limit:.0f}"),
                ("fire",),
            )
        throttled = s.get("throttled") or {}
        raw = int(throttled.get("raw", "0x0"), 16) if throttled else 0
        self._raise(
            "power", bool(raw & (1 << 0 | 1 << 16)), False,  # stays armed until restart (bit 16 is sticky)
            tr("Under-voltage detected"),
            tr("The power supply can't keep up. Use a proper 5 V / 2.5 A supply and a short, thick cable: "
               "under-voltage causes crashes and SD card corruption."),
            ("electric_plug",),
        )
        free_gb = s.get("disk_free_gb")
        if free_gb is not None:
            limit_gb = float(cfg["disk_warning_gb"])
            self._raise(
                "disk", free_gb < limit_gb, free_gb > limit_gb * 1.5,
                tr("SD card almost full: {free} GB free", free=free_gb),
                tr("Free up space (e.g. sudo apt clean, sudo journalctl --vacuum-size=100M)."),
                ("floppy_disk",),
            )
        mem = s.get("mem_available_mb")
        if mem:
            limit_mb = float(cfg["mem_warning_mb"])
            self._raise(
                "memory", mem < limit_mb, mem > limit_mb * 2,
                tr("Pi is low on memory: {mem} MB left", mem=mem),
                tr("Things may slow down or get killed. Large blocklists and many music servers use the most."),
                ("warning",),
            )

    def _sample(self) -> dict[str, Any]:
        cpu_percent = None
        now_cpu = _cpu_times()
        if now_cpu and self._prev_cpu:
            total = now_cpu[0] - self._prev_cpu[0]
            idle = now_cpu[1] - self._prev_cpu[1]
            cpu_percent = round(100 * (1 - idle / total), 1) if total > 0 else 0.0
        self._prev_cpu = now_cpu
        mem = _meminfo()
        disk = shutil.disk_usage("/")
        uptime = _read("/proc/uptime")
        model = _read("/proc/device-tree/model")
        return {
            "time": time.time(),
            "model": model.rstrip("\x00") if model else None,
            "cpu_temp_c": _cpu_temp(),
            "cpu_percent": cpu_percent,
            "load": list(os.getloadavg()) if hasattr(os, "getloadavg") else [],  # not on Windows
            "mem_total_mb": mem.get("MemTotal", 0) // 2**20,
            "mem_available_mb": mem.get("MemAvailable", 0) // 2**20,
            "disk_total_gb": round(disk.total / 2**30, 1),
            "disk_free_gb": round(disk.free / 2**30, 1),
            "system_uptime_h": round(float(uptime.split()[0]) / 3600, 1) if uptime else None,
            "throttled": _throttled(),
        }

    def status(self) -> dict[str, Any]:
        s = self.latest
        if not s:
            return {}
        out = {
            "cpu_temp": f"{s['cpu_temp_c']} °C" if s["cpu_temp_c"] is not None else "n/a",
            "cpu": f"{s['cpu_percent']}%" if s["cpu_percent"] is not None else "n/a",
            "load": " ".join(f"{x:.2f}" for x in s["load"]),
            "memory": f"{s['mem_available_mb']} / {s['mem_total_mb']} MB free",
            "disk": f"{s['disk_free_gb']} / {s['disk_total_gb']} GB free",
        }
        if s["throttled"] and s["throttled"]["flags"]:
            out["power"] = ", ".join(s["throttled"]["flags"])
        return out

    def api_routes(self) -> list[Route]:
        return [
            Route("GET", "now", self._api_now, "Latest raw sample"),
            Route("GET", "history", self._api_history, "Temperature/CPU history"),
        ]

    async def _api_now(self, request: web.Request) -> dict[str, Any]:
        return self.latest

    async def _api_history(self, request: web.Request) -> dict[str, Any]:
        return {"interval": self.config["interval"], "samples": list(self.history)}
