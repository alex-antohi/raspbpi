"""Small network helpers."""

from __future__ import annotations

import socket


def lan_addresses() -> list[str]:
    """The IPv4 address other devices on the LAN reach this machine at (no packets are sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET: only picks the outgoing interface
            ip = s.getsockname()[0]
    except OSError:
        return []
    return [] if ip.startswith("127.") else [ip]
