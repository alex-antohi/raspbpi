"""Base class for raspbpi modules.

A module is a long-running service inside the raspbpi process. Subclass
:class:`Module`, give it a unique ``name`` and implement ``on_start`` /
``on_stop``. Drop the file into ``raspbpi/modules/`` (or a configured plugin
directory) and it is discovered automatically.

Minimal example::

    from raspbpi.core import Module, Route

    class Hello(Module):
        name = "hello"
        description = "Says hello every minute"
        default_config = {"interval": 60}

        async def on_start(self):
            self.count = 0
            self.create_task(self._loop())

        async def _loop(self):
            while True:
                self.count += 1
                self.log.info("hello #%d", self.count)
                await asyncio.sleep(self.config["interval"])

        def status(self):
            return {"greetings": self.count}

        def api_routes(self):
            return [Route("GET", "count", self._count)]

        async def _count(self, request):
            return {"count": self.count}
"""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from aiohttp import web

    from .manager import ModuleManager


class ModuleState(str, enum.Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    FAILED = "failed"


class FatalModuleError(Exception):
    """Raise when retrying cannot help (bad config, missing binary, invalid token).

    The manager will not auto-restart a module that failed with this error.
    """


class NotConfiguredError(FatalModuleError):
    """The module needs setting up first (e.g. a token). Shown in the dashboard,
    but - unlike a real failure - not pushed to your phone as an alert."""


class ApiError(Exception):
    """Raise from an API handler to return a JSON error with an HTTP status."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


Handler = Callable[["web.Request"], Awaitable[Any]]


@dataclass(frozen=True)
class Route:
    """An HTTP endpoint exposed by a module at ``/api/m/<module>/<path>``.

    The handler receives the aiohttp request and may return a dict/list
    (serialised as JSON), ``None`` (``{"ok": true}``) or an aiohttp response.
    """

    method: str
    path: str
    handler: Handler
    description: str = ""


class Module:
    #: Unique identifier used in the config file, API and CLI.
    name: ClassVar[str] = ""
    #: One-line human readable description.
    description: ClassVar[str] = ""
    #: Defaults merged under ``modules.<name>`` from the config file.
    default_config: ClassVar[dict[str, Any]] = {}
    start_timeout: ClassVar[float] = 60.0
    stop_timeout: ClassVar[float] = 30.0

    def __init__(self, manager: ModuleManager, config: dict[str, Any], data_dir: Path):
        self.manager = manager
        self.config = config
        #: Private, persistent directory for this module (created on start).
        self.data_dir = data_dir
        self.log = logging.getLogger(f"raspbpi.{self.name}")
        self.state = ModuleState.STOPPED
        self.error: str | None = None
        self.started_at: float | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._generation = 0

    # ----------------------------------------------------------- overridables
    async def on_start(self) -> None:
        """Start the service. Raise to signal failure. Must not block forever:
        spawn long-running work with :meth:`create_task`."""

    async def on_stop(self) -> None:
        """Release resources. Tasks from :meth:`create_task` are cancelled
        automatically afterwards. Also called to clean up after a failed start,
        so it must cope with a partially started module."""

    def status(self) -> dict[str, Any]:
        """Extra JSON-serialisable status shown in the dashboard/CLI."""
        return {}

    def api_routes(self) -> list[Route]:
        """HTTP endpoints served at ``/api/m/<name>/<path>`` while running."""
        return []

    # ---------------------------------------------------------------- helpers
    @property
    def running(self) -> bool:
        return self.state is ModuleState.RUNNING

    def notify(self, title: str, message: str = "", **kwargs: Any) -> Any:
        """Send an alert to the dashboard and (if the notify module runs) your phone.

        Keyword args: ``priority`` 1-5 (2 = silent, 3 = normal, 4 = high),
        ``tags`` (ntfy emoji names like "warning"), ``view`` (dashboard tab to
        open on tap), ``kind`` (category, used for filtering).
        """
        kwargs.setdefault("source", self.name)
        return self.manager.notify(title, message, **kwargs)

    def create_task(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        name: str | None = None,
        critical: bool = True,
    ) -> asyncio.Task[Any]:
        """Run ``coro`` in the background, tied to this module's lifetime.

        ``critical`` tasks are expected to live as long as the module: if one
        raises (or returns) while the module is running, the module is marked
        as failed and, if ``autorestart`` is enabled, restarted with backoff.
        Non-critical task errors are only logged.
        """
        task_name = f"{self.name}:{name or getattr(coro, '__qualname__', 'task')}"
        task = asyncio.get_running_loop().create_task(coro, name=task_name)
        self._tasks.add(task)
        generation = self._generation

        def _done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if not critical:
                if exc is not None:
                    self.log.error("Background task %s failed", t.get_name(), exc_info=exc)
                return
            if exc is None:
                exc = RuntimeError(f"task {t.get_name()} exited unexpectedly")
            self.manager.task_crashed(self, generation, exc)

        task.add_done_callback(_done)
        return task

    async def _cancel_tasks(self, timeout: float = 10.0) -> None:
        tasks = [t for t in self._tasks if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            for t in pending:
                self.log.warning("Task %s did not stop within %.0fs", t.get_name(), timeout)
        self._tasks.clear()
