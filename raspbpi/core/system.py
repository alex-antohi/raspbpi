"""Host information and power control (reboot / shutdown of the Pi)."""

from __future__ import annotations

import asyncio
import os
import platform
import socket
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from .. import __version__

STARTED = time.time()

POWER_COMMANDS = {
    "reboot": ["systemctl", "--no-ask-password", "reboot"],
    "shutdown": ["systemctl", "--no-ask-password", "poweroff"],
}


class PowerError(Exception):
    pass


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text().strip().rstrip("\x00")
    except OSError:
        return None


def _os_name() -> str | None:
    for line in (_read("/etc/os-release") or "").splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip('"')
    return None


def system_info(allow_power: bool, hostname: str | None = None) -> dict[str, Any]:
    uptime = _read("/proc/uptime")
    return {
        "hostname": hostname or socket.gethostname(),
        "model": _read("/proc/device-tree/model"),
        "os": _os_name(),
        "kernel": platform.release(),
        "python": platform.python_version(),
        "version": __version__,
        "pid": os.getpid(),
        "server_started": STARTED,
        "server_uptime": round(time.time() - STARTED),
        "system_uptime": round(float(uptime.split()[0])) if uptime else None,
        # systemd sets INVOCATION_ID: only then does "restart" bring us back
        "under_systemd": bool(os.environ.get("INVOCATION_ID")),
        "allow_power": allow_power,
        "power_available": bool(shutil.which("systemctl")) and sys.platform.startswith("linux"),
    }


async def power(action: str) -> None:
    """Reboot or shut down the Pi through systemd/logind.

    As the unprivileged ``raspbpi`` user this needs the polkit rule that
    install.sh writes to /etc/polkit-1/rules.d/50-raspbpi.rules.
    """
    command = POWER_COMMANDS.get(action)
    if command is None:
        raise PowerError(f"unknown power action {action!r}")
    if not shutil.which(command[0]):
        raise PowerError("systemctl not found (not a systemd system?)")
    proc = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
    except TimeoutError:
        return  # already going down
    if proc.returncode != 0:
        detail = stderr.decode(errors="replace").strip() or f"exit code {proc.returncode}"
        hint = ""
        if "access denied" in detail.lower() or "interactive authentication" in detail.lower():
            hint = " - re-run install.sh to add the polkit rule that allows this"
        raise PowerError(f"{action} failed: {detail}{hint}")
