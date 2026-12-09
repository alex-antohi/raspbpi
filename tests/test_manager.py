import asyncio
import json

import pytest

from raspbpi.core import FatalModuleError, Module, ModuleState
from raspbpi.core import manager as manager_mod
from raspbpi.core.manager import ModuleError


class Good(Module):
    name = "good"
    default_config = {"value": 1}

    async def on_start(self):
        self.started = getattr(self, "started", 0) + 1
        self.create_task(asyncio.sleep(3600), name="forever")

    async def on_stop(self):
        self.stopped = getattr(self, "stopped", 0) + 1

    def status(self):
        return {"value": self.config["value"]}


class Crashy(Module):
    name = "crashy"

    async def on_start(self):
        self.starts = getattr(self, "starts", 0) + 1

        async def boom():
            await asyncio.sleep(0.01)
            raise RuntimeError("kaboom")

        if self.starts == 1:
            self.create_task(boom())


class Fatal(Module):
    name = "fatal"

    async def on_start(self):
        self.attempts = getattr(self, "attempts", 0) + 1
        raise FatalModuleError("missing token")


async def wait_for_state(module, state, timeout=2.0):
    for _ in range(int(timeout / 0.01)):
        if module.state is state:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{module.name} is {module.state}, expected {state}")


async def test_start_stop_and_status(make_manager):
    m = make_manager({"good": {"enabled": True, "value": 42}})
    good = m.add_module(Good)
    await m.start_enabled()
    assert good.state is ModuleState.RUNNING
    assert m.info("good")["status"] == {"value": 42}
    await m.stop("good")
    assert good.state is ModuleState.STOPPED and good.stopped == 1
    assert not good._tasks  # background task cancelled
    await m.restart("good")
    assert good.started == 2
    await m.shutdown()
    assert good.state is ModuleState.STOPPED


async def test_crash_triggers_autorestart(make_manager, monkeypatch):
    monkeypatch.setattr(manager_mod, "RESTART_BASE_DELAY", 0.05)
    m = make_manager({"crashy": {"enabled": True}})
    crashy = m.add_module(Crashy)
    await m.start("crashy")
    await wait_for_state(crashy, ModuleState.FAILED)
    assert "kaboom" in crashy.error
    await wait_for_state(crashy, ModuleState.RUNNING)
    assert crashy.starts == 2
    await m.shutdown()


async def test_fatal_error_is_not_retried(make_manager, monkeypatch):
    monkeypatch.setattr(manager_mod, "RESTART_BASE_DELAY", 0.01)
    m = make_manager({"fatal": {"enabled": True}})
    fatal = m.add_module(Fatal)
    with pytest.raises(ModuleError, match="missing token"):
        await m.start("fatal")
    await asyncio.sleep(0.1)
    assert fatal.attempts == 1 and fatal.state is ModuleState.FAILED
    assert m.info("fatal")["next_restart_in"] is None


async def test_persisted_enabled_state(make_manager):
    m = make_manager({"good": {"enabled": True}})
    m.add_module(Good)
    await m.start("good", persist=True)
    await m.stop("good", persist=True)
    assert m.is_enabled("good") is False
    state = json.loads((m.data_dir / "state.json").read_text())
    assert state["modules"]["good"] == {"enabled": False, "config_enabled": True}

    # Same config on next boot: the API choice is remembered
    m2 = make_manager({"good": {"enabled": True}})
    m2._state = m2._load_state()
    m2.add_module(Good)
    assert m2.is_enabled("good") is False

    # Module off in config, started from the dashboard: stays on across reboots...
    m3 = make_manager({"good": {"enabled": False}})
    m3._state = m3._load_state()
    m3.add_module(Good)
    assert m3.is_enabled("good") is False  # old override was for enabled: true
    await m3.start("good", persist=True)
    await m3.shutdown()
    m4 = make_manager({"good": {"enabled": False}})
    m4._state = m4._load_state()
    m4.add_module(Good)
    assert m4.is_enabled("good") is True
    # ...until the config file's `enabled` is edited: then the file wins
    m5 = make_manager({"good": {"enabled": True}})
    m5._state = {"modules": {"good": {"enabled": False, "config_enabled": False}}}
    m5.add_module(Good)
    assert m5.is_enabled("good") is True


async def test_plugin_discovery(tmp_path, make_manager):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "hello.py").write_text(
        "from raspbpi.core import Module\n"
        "class Hello(Module):\n"
        "    name = 'hello'\n"
        "    async def on_start(self):\n"
        "        self.ok = True\n"
    )
    (plugins / "broken.py").write_text("import does_not_exist\n")
    m = make_manager({"hello": {"enabled": True}})
    m.config["server"]["plugin_dirs"] = [str(plugins)]
    m.discover()
    assert {"adblock", "music", "sysinfo", "hello"} <= set(m.entries)
    assert "broken" in m.unavailable
    await m.start("hello")
    assert m.get("hello").ok
    assert m.info("broken")["state"] == "unavailable"
    await m.shutdown()
