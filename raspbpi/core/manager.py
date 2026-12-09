"""Module lifecycle: discovery, start/stop, crash supervision, persisted state."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from . import alerts
from .alerts import AlertBus
from .config import ConfigError, deep_merge, load_config
from .discovery import discover_modules
from .i18n import tr
from .module import FatalModuleError, Module, ModuleState, NotConfiguredError

log = logging.getLogger("raspbpi.manager")

RESTART_BASE_DELAY = 5.0
RESTART_MAX_DELAY = 300.0
STABLE_UPTIME = 60.0  # a crash after this long resets the backoff


class ModuleNotFound(KeyError):
    def __str__(self) -> str:
        return f"unknown module {self.args[0]!r}"


class ModuleError(Exception):
    """Start/stop of a module failed."""


def _describe(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timed out"
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class _Entry:
    def __init__(self, cls: type[Module], module: Module):
        self.cls = cls
        self.module = module
        self.lock = asyncio.Lock()
        self.autorestart = True
        self.failures = 0
        self.restarts = 0  # automatic restarts since the process started (for /metrics)
        self.restart_task: asyncio.Task[None] | None = None
        self.next_restart_at: float | None = None
        self.alerted = False  # a failure alert was sent; send "recovered" next


class ModuleManager:
    def __init__(self, config: dict[str, Any], config_path: Path | None = None):
        self.config = config
        self.config_path = config_path
        self.data_dir = Path(config["server"]["data_dir"])
        self.entries: dict[str, _Entry] = {}
        self.unavailable: dict[str, str] = {}
        self._state_file = self.data_dir / "state.json"
        self._state: dict[str, Any] = {"modules": {}}
        self._background: set[asyncio.Task[Any]] = set()
        self._shutting_down = False
        self.alerts = AlertBus()

    def notify(self, title: str, message: str = "", **kwargs: Any) -> alerts.Alert:
        """Raise an alert (shown in the dashboard, pushed by the notify module)."""
        return self.alerts.notify(title, message, **kwargs)

    # ------------------------------------------------------------- discovery
    def discover(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._state = self._load_state()
        classes, errors = discover_modules(self.config["server"].get("plugin_dirs"))
        self.unavailable = errors
        for name, cls in sorted(classes.items()):
            module = cls(self, self.module_config(name, cls), self.data_dir / name)
            self.entries[name] = _Entry(cls, module)
        for name in self.config["modules"]:
            if name not in self.entries and name not in self.unavailable:
                log.warning("Config mentions unknown module %r", name)
        log.info(
            "Modules: %s%s",
            ", ".join(self.entries) or "(none)",
            f" (unavailable: {', '.join(errors)})" if errors else "",
        )

    def add_module(self, cls: type[Module]) -> Module:
        """Register a module class programmatically (useful for tests/embedding)."""
        module = cls(self, self.module_config(cls.name, cls), self.data_dir / cls.name)
        self.entries[cls.name] = _Entry(cls, module)
        return module

    # ---------------------------------------------------------------- config
    def module_config(self, name: str, cls: type[Module]) -> dict[str, Any]:
        defaults = {"enabled": False, "autorestart": True, **cls.default_config}
        return deep_merge(defaults, self.config["modules"].get(name) or {})

    def reload_config(self) -> None:
        """Re-read the config file so a module restart picks up edits."""
        if self.config_path is None:
            return
        try:
            self.config = load_config(self.config_path)
        except ConfigError as exc:
            log.error("Keeping previous config: %s", exc)

    # ----------------------------------------------------------------- state
    def _load_state(self) -> dict[str, Any]:
        try:
            data = json.loads(self._state_file.read_text())
            if isinstance(data, dict) and isinstance(data.get("modules"), dict):
                return data
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning("Ignoring unreadable %s: %s", self._state_file, exc)
        return {"modules": {}}

    def _save_state(self) -> None:
        tmp = self._state_file.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self._state, indent=2))
            os.replace(tmp, self._state_file)
        except OSError as exc:
            log.error("Cannot save %s: %s", self._state_file, exc)

    def _config_enabled(self, name: str) -> bool:
        entry = self._entry(name)
        return bool(self.module_config(name, entry.cls).get("enabled"))

    def is_enabled(self, name: str) -> bool:
        """Should the module run at boot?

        Start/stop through the API is remembered in ``state.json``. If the
        ``enabled`` flag in the config file is edited afterwards, the config
        file wins again.
        """
        config_enabled = self._config_enabled(name)
        override = self._state["modules"].get(name)
        if override and override.get("config_enabled") == config_enabled:
            return bool(override.get("enabled"))
        return config_enabled

    def _persist_enabled(self, name: str, enabled: bool) -> None:
        config_enabled = self._config_enabled(name)
        if enabled == config_enabled:
            self._state["modules"].pop(name, None)
        else:
            self._state["modules"][name] = {"enabled": enabled, "config_enabled": config_enabled}
        self._save_state()

    # ------------------------------------------------------------- lifecycle
    def _entry(self, name: str) -> _Entry:
        try:
            return self.entries[name]
        except KeyError:
            raise ModuleNotFound(name) from None

    def get(self, name: str) -> Module:
        return self._entry(name).module

    async def start_enabled(self) -> None:
        names = [n for n in self.entries if self.is_enabled(n)]
        if not names:
            log.info("No modules enabled")
            return

        async def _try(name: str) -> None:
            try:
                await self.start(name)
            except ModuleError:
                pass  # already logged

        await asyncio.gather(*(_try(n) for n in names))

    async def start(self, name: str, *, persist: bool = False) -> None:
        entry = self._entry(name)
        if persist:
            self._persist_enabled(name, True)
            entry.failures = 0
            entry.alerted = False
        self._cancel_restart(entry)
        async with entry.lock:
            await self._start_locked(entry, automatic=not persist)

    async def stop(self, name: str, *, persist: bool = False) -> None:
        entry = self._entry(name)
        if persist:
            self._persist_enabled(name, False)
        entry.alerted = False
        self._cancel_restart(entry)
        async with entry.lock:
            await self._stop_locked(entry)

    async def restart(self, name: str, *, persist: bool = False) -> None:
        entry = self._entry(name)
        if persist:
            self._persist_enabled(name, True)
            entry.failures = 0
            entry.alerted = False
        self._cancel_restart(entry)
        async with entry.lock:
            await self._stop_locked(entry)
            await self._start_locked(entry, automatic=not persist)

    async def shutdown(self) -> None:
        self._shutting_down = True
        for entry in self.entries.values():
            self._cancel_restart(entry)
        await asyncio.gather(
            *(self._shutdown_one(e) for e in self.entries.values()), return_exceptions=True
        )
        for task in list(self._background):
            task.cancel()

    async def _shutdown_one(self, entry: _Entry) -> None:
        async with entry.lock:
            await self._stop_locked(entry)

    async def _start_locked(self, entry: _Entry, automatic: bool = True) -> None:
        m = entry.module
        if m.state is ModuleState.RUNNING:
            return
        self.reload_config()
        m.config = self.module_config(m.name, entry.cls)
        entry.autorestart = bool(m.config.get("autorestart", True))
        m.data_dir.mkdir(parents=True, exist_ok=True)
        m._generation += 1
        m.state = ModuleState.STARTING
        m.error = None
        m.log.info("Starting")
        try:
            await asyncio.wait_for(m.on_start(), timeout=m.start_timeout)
        except asyncio.CancelledError:
            await self._cleanup(m)
            m.state = ModuleState.STOPPED
            raise
        except Exception as exc:  # noqa: BLE001
            await self._cleanup(m)
            m.state = ModuleState.FAILED
            m.error = _describe(exc)
            if isinstance(exc, FatalModuleError):
                m.log.error("Start failed: %s", exc)
            else:  # network/OS errors are expected (e.g. at boot): no traceback
                m.log.error("Start failed: %s", m.error, exc_info=not isinstance(exc, (TimeoutError, OSError)))
            self._schedule_restart(entry, exc)
            if automatic and not isinstance(exc, NotConfiguredError):
                self._alert_failure(entry, tr("{name} failed to start", name=m.name))
            raise ModuleError(f"{m.name}: {m.error}") from exc
        m.state = ModuleState.RUNNING
        m.started_at = time.time()
        m.log.info("Running")
        if entry.alerted:
            entry.alerted = False
            self.notify(
                tr("{name} is running again", name=m.name),
                source=m.name,
                kind="module_recovered",
                priority=alerts.DEFAULT,
                tags=("white_check_mark",),
                view="home",
            )

    async def _stop_locked(self, entry: _Entry) -> None:
        m = entry.module
        if m.state in (ModuleState.STOPPED, ModuleState.FAILED):
            m.state = ModuleState.STOPPED
            return
        m.state = ModuleState.STOPPING
        m.log.info("Stopping")
        await self._cleanup(m)
        m.state = ModuleState.STOPPED
        m.started_at = None
        m.log.info("Stopped")

    async def _cleanup(self, m: Module) -> None:
        try:
            await asyncio.wait_for(m.on_stop(), timeout=m.stop_timeout)
        except Exception as exc:  # noqa: BLE001
            m.log.warning("Error while stopping: %s", _describe(exc), exc_info=True)
        await m._cancel_tasks()

    # ----------------------------------------------------------- supervision
    def task_crashed(self, module: Module, generation: int, exc: BaseException) -> None:
        """Called (synchronously) when a critical module task dies."""
        if self._shutting_down or generation != module._generation:
            return
        if module.state not in (ModuleState.RUNNING, ModuleState.STARTING):
            return
        entry = self.entries.get(module.name)
        if entry is None or entry.module is not module:
            return
        self._spawn(self._handle_crash(entry, generation, exc))

    async def _handle_crash(self, entry: _Entry, generation: int, exc: BaseException) -> None:
        async with entry.lock:
            m = entry.module
            if m.state is not ModuleState.RUNNING or m._generation != generation:
                return
            m.log.error("Crashed: %s", _describe(exc), exc_info=exc)
            m.state = ModuleState.STOPPING
            await self._cleanup(m)
            m.state = ModuleState.FAILED
            m.error = _describe(exc)
            if m.started_at and time.time() - m.started_at > STABLE_UPTIME:
                entry.failures = 0
            m.started_at = None
            self._schedule_restart(entry, exc)
            self._alert_failure(entry, tr("{name} crashed", name=m.name))

    def _alert_failure(self, entry: _Entry, title: str) -> None:
        """One alert per failure streak (retries don't re-alert)."""
        if entry.alerted:
            return
        entry.alerted = True
        m = entry.module
        message = m.error or tr("unknown error")
        if entry.next_restart_at:
            message += "\n" + tr("Retrying in {seconds}s.", seconds=max(1, round(entry.next_restart_at - time.time())))
        else:
            message += "\n" + tr("Not retrying: fix the problem, then start it from the dashboard.")
        self.notify(title, message, source=m.name, kind="module_failed", priority=alerts.HIGH, tags=("warning",), view="home")

    def _schedule_restart(self, entry: _Entry, exc: BaseException) -> None:
        m = entry.module
        if self._shutting_down or not entry.autorestart or isinstance(exc, FatalModuleError):
            return
        delay = min(RESTART_MAX_DELAY, RESTART_BASE_DELAY * (2**entry.failures))
        entry.failures += 1
        entry.next_restart_at = time.time() + delay
        m.log.warning("Restarting in %.0fs (attempt %d)", delay, entry.failures)
        entry.restart_task = self._spawn(self._delayed_restart(entry, delay))

    async def _delayed_restart(self, entry: _Entry, delay: float) -> None:
        await asyncio.sleep(delay)
        entry.restart_task = None
        entry.next_restart_at = None
        async with entry.lock:
            if entry.module.state is not ModuleState.FAILED:
                return
            entry.restarts += 1
            try:
                await self._start_locked(entry)
            except ModuleError:
                pass  # logged; next retry already scheduled

    def _cancel_restart(self, entry: _Entry) -> None:
        if entry.restart_task is not None and entry.restart_task is not asyncio.current_task():
            entry.restart_task.cancel()
        entry.restart_task = None
        entry.next_restart_at = None

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    # ---------------------------------------------------------------- report
    def info(self, name: str) -> dict[str, Any]:
        if name in self.unavailable and name not in self.entries:
            return {"name": name, "state": "unavailable", "error": self.unavailable[name]}
        entry = self._entry(name)
        m = entry.module
        status: dict[str, Any] = {}
        if m.state is ModuleState.RUNNING:
            try:
                status = m.status()
            except Exception as exc:  # noqa: BLE001
                status = {"status_error": _describe(exc)}
        now = time.time()
        return {
            "name": name,
            "description": m.description,
            "state": m.state.value,
            "enabled": self.is_enabled(name),
            "autorestart": entry.autorestart,
            "error": m.error,
            "started_at": m.started_at,
            "uptime": round(now - m.started_at) if m.started_at else None,
            "next_restart_in": (
                max(0, round(entry.next_restart_at - now)) if entry.next_restart_at else None
            ),
            "status": status,
            "routes": [
                {"method": r.method.upper(), "path": r.path, "description": r.description}
                for r in m.api_routes()
            ],
        }

    def all_info(self) -> list[dict[str, Any]]:
        names = sorted(set(self.entries) | set(self.unavailable))
        return [self.info(n) for n in names]
