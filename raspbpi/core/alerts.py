"""Alerts: things worth telling you about (crashes, overheating, DNS down...).

Anything can raise an alert with ``manager.notify(...)`` (modules use
``self.notify(...)``). Alerts are kept in a short history for the dashboard
and handed to listeners - the ``notify`` module listens and pushes them to
your phone.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

log = logging.getLogger("raspbpi.alerts")

# Same scale as ntfy: 1 min, 2 low (silent), 3 default, 4 high, 5 urgent
MIN, LOW, DEFAULT, HIGH, URGENT = 1, 2, 3, 4, 5


@dataclass(frozen=True)
class Alert:
    id: int
    time: float
    source: str  # module name or "raspbpi"
    kind: str  # module_failed, module_recovered, startup, health, dns, test, custom
    title: str
    message: str = ""
    priority: int = DEFAULT
    tags: tuple[str, ...] = field(default_factory=tuple)  # ntfy emoji shortcodes
    view: str | None = None  # dashboard tab to open: home, adblock, music, system, logs

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["tags"] = list(self.tags)
        return data


Listener = Callable[[Alert], None]


class AlertBus:
    def __init__(self, history: int = 100):
        self.history: deque[Alert] = deque(maxlen=history)
        self._listeners: list[Listener] = []
        self._next_id = 1

    def add_listener(self, listener: Listener) -> None:
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: Listener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def notify(
        self,
        title: str,
        message: str = "",
        *,
        source: str = "raspbpi",
        kind: str = "custom",
        priority: int = DEFAULT,
        tags: Iterable[str] = (),
        view: str | None = None,
    ) -> Alert:
        alert = Alert(
            id=self._next_id,
            time=time.time(),
            source=source,
            kind=kind,
            title=str(title)[:200],
            message=str(message)[:2000],
            priority=max(MIN, min(URGENT, int(priority))),
            tags=tuple(tags),
            view=view,
        )
        self._next_id += 1
        self.history.append(alert)
        log.log(
            logging.WARNING if alert.priority >= HIGH else logging.INFO,
            "Alert from %s: %s%s",
            source,
            alert.title,
            f" - {alert.message.splitlines()[0]}" if alert.message else "",
        )
        for listener in list(self._listeners):
            try:
                listener(alert)
            except Exception:  # noqa: BLE001 - a broken listener must not break the caller
                log.exception("Alert listener failed")
        return alert

    def recent(self, limit: int = 50, since: float = 0.0, min_priority: int = MIN) -> list[dict[str, Any]]:
        out = [a.to_dict() for a in self.history if a.time >= since and a.priority >= min_priority]
        return list(reversed(out))[:limit]
