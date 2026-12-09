"""Example plugin: Wake-on-LAN.

Shows everything a module can do: config with defaults, a background task,
status for the dashboard, and HTTP endpoints.

Install it:
    sudo cp examples/wakeonlan.py /etc/raspbpi/modules/

Configure it in /etc/raspbpi/config.yaml:
    modules:
      wakeonlan:
        enabled: true
        devices:
          gaming-pc: "AA:BB:CC:DD:EE:FF"

Then restart raspbpi (sudo systemctl restart raspbpi) so the new file is
discovered, and use it:
    raspbpi api m/wakeonlan/wake -d '{"device": "gaming-pc"}'
"""

from __future__ import annotations

import asyncio
import re
import socket
import time
from typing import Any

from aiohttp import web

from raspbpi.core import ApiError, FatalModuleError, Module, Route
from raspbpi.core.web import read_json

MAC_RE = re.compile(r"^([0-9a-f]{2}[:-]){5}[0-9a-f]{2}$", re.IGNORECASE)


def magic_packet(mac: str) -> bytes:
    raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    return b"\xff" * 6 + raw * 16


class WakeOnLan(Module):
    name = "wakeonlan"
    description = "Wake computers on your LAN (example plugin)"
    default_config = {"devices": {}, "broadcast": "255.255.255.255", "port": 9}

    async def on_start(self) -> None:
        devices = self.config["devices"] or {}
        for device, mac in devices.items():
            if not MAC_RE.match(str(mac)):
                # FatalModuleError = config problem, don't auto-restart
                raise FatalModuleError(f"invalid MAC address for {device!r}: {mac!r}")
        self.devices: dict[str, str] = {str(k): str(v) for k, v in devices.items()}
        self.history: list[dict[str, Any]] = []

    def wake(self, device: str) -> None:
        mac = self.devices.get(device)
        if mac is None:
            raise ApiError(404, f"unknown device {device!r}; known: {', '.join(self.devices) or 'none'}")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.sendto(magic_packet(mac), (self.config["broadcast"], int(self.config["port"])))
        self.history.append({"device": device, "time": time.time()})
        del self.history[:-20]
        self.log.info("Sent wake packet to %s (%s)", device, mac)

    def status(self) -> dict[str, Any]:
        last = self.history[-1] if self.history else None
        return {
            "devices": list(self.devices),
            "last_wake": f"{last['device']} at {time.strftime('%H:%M', time.localtime(last['time']))}" if last else None,
        }

    def api_routes(self) -> list[Route]:
        return [
            Route("GET", "devices", self._devices, "Configured devices"),
            Route("POST", "wake", self._wake, '{"device": "name"}'),
        ]

    async def _devices(self, request: web.Request) -> dict[str, Any]:
        return {"devices": self.devices, "history": self.history}

    async def _wake(self, request: web.Request) -> dict[str, Any]:
        body = await read_json(request)
        await asyncio.to_thread(self.wake, str(body.get("device", "")))
        return {"ok": True}
