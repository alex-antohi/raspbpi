"""Process entry point: load config, start web + enabled modules, wait for a signal."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import tempfile
from pathlib import Path

from .. import __version__
from . import alerts
from .config import load_config
from .i18n import set_language, tr
from .logbuffer import LOG_BUFFER
from .manager import ModuleManager
from .module import ModuleState
from .web import WebServer

#: Exit code that asks systemd (Restart=on-failure) to start us again.
RESTART_EXIT_CODE = 3
#: Exists while raspbpi runs; still there at startup = we didn't shut down cleanly.
RUNNING_MARKER = "running.marker"
JUST_BOOTED_SECONDS = 300

log = logging.getLogger("raspbpi")


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    if LOG_BUFFER not in root.handlers:
        root.addHandler(LOG_BUFFER)  # feeds the dashboard's Logs tab
    # discord.py is chatty at INFO about gateway internals (keep it when debugging)
    if logging.getLogger().level > logging.DEBUG:
        logging.getLogger("discord.gateway").setLevel(logging.WARNING)
        logging.getLogger("discord.client").setLevel(logging.WARNING)


def _system_uptime() -> float | None:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def startup_alert(manager: ModuleManager, unclean: bool, uptime: float | None) -> None:
    """Tell the user we're up - loudly if the last shutdown wasn't clean."""
    just_booted = uptime is not None and uptime < JUST_BOOTED_SECONDS
    running = [n for n, e in manager.entries.items() if e.module.state is ModuleState.RUNNING]
    failed = [n for n, e in manager.entries.items() if e.module.state is ModuleState.FAILED]
    detail = tr("Running: {names}", names=", ".join(running) or tr("nothing"))
    if failed:
        detail += "\n" + tr("Failed: {names}", names=", ".join(failed))
    if unclean and just_booted:
        title, priority, tags = tr("Pi restarted unexpectedly"), alerts.HIGH, ("zap",)
        detail = tr("Power cut or crash? ") + detail
    elif unclean:
        title, priority, tags = tr("raspbpi restarted after a crash"), alerts.HIGH, ("warning",)
    elif just_booted:
        title, priority, tags = tr("Pi is up"), alerts.LOW, ("white_check_mark",)
    else:
        title, priority, tags = tr("raspbpi restarted"), alerts.LOW, ("arrows_counterclockwise",)
    manager.notify(title, detail, kind="startup", priority=priority, tags=tags, view="home")


async def run(config_path: Path | None, *, demo: bool = False, port: int | None = None) -> int:
    """Run until SIGINT/SIGTERM. Returns the process exit code.

    ``demo`` runs the dashboard with fake data and no Pi hardware (see ``raspbpi.demo``).
    ``port`` overrides ``web.port``.
    """
    demo_dir = None
    if demo:
        from .. import demo as demo_mode

        demo_dir = tempfile.mkdtemp(prefix="raspbpi-demo-")
        config_path = None  # never read (or write) the real config in demo mode
        config = demo_mode.demo_config(demo_dir, port)
    else:
        config = load_config(config_path)
        if port is not None:
            config["web"]["port"] = port
    setup_logging(config["server"].get("log_level", "INFO"))
    set_language(config["server"].get("language"))
    log.info("raspbpi %s starting (config: %s)", __version__, config_path or "built-in defaults")

    manager = ModuleManager(config, config_path)
    manager.discover()
    if demo:
        demo_mode.apply_demo(manager)
        log.warning("DEMO MODE: fake data, nothing here is real")
    marker = manager.data_dir / RUNNING_MARKER
    unclean = marker.exists()
    try:
        marker.write_text(str(os.getpid()))
    except OSError as exc:
        log.warning("Cannot write %s: %s", marker, exc)

    stop = asyncio.Event()
    exit_code = 0

    def request_restart() -> None:
        nonlocal exit_code
        exit_code = RESTART_EXIT_CODE
        stop.set()

    web_server = None
    if config["web"].get("enabled", True):
        web_server = WebServer(manager, config["web"], on_restart=None if demo else request_restart)
        try:
            await web_server.start()
        except OSError as exc:
            log.error("Web dashboard could not start: %s", exc)
            web_server = None

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # pragma: no cover - non-Unix
            pass

    async def boot() -> None:
        await manager.start_enabled()
        startup_alert(manager, unclean, _system_uptime())

    starter = asyncio.create_task(boot())
    await stop.wait()
    log.info("Shutting down")
    starter.cancel()
    await asyncio.gather(starter, return_exceptions=True)
    await manager.shutdown()
    if web_server is not None:
        await web_server.stop()
    marker.unlink(missing_ok=True)  # clean shutdown
    if demo_dir:
        shutil.rmtree(demo_dir, ignore_errors=True)
    log.info("Bye" if exit_code == 0 else "Exiting with code %d so systemd restarts us", exit_code)
    return exit_code
