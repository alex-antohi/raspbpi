"""Find Module subclasses in the built-in package and in plugin directories."""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
import pkgutil
import sys
import traceback
from pathlib import Path
from types import ModuleType

from .module import Module

log = logging.getLogger("raspbpi.discovery")

BUILTIN_PACKAGE = "raspbpi.modules"
PLUGIN_PACKAGE = "raspbpi_plugins"


def _module_classes(mod: ModuleType) -> list[type[Module]]:
    found = []
    for _, obj in inspect.getmembers(mod, inspect.isclass):
        if (
            issubclass(obj, Module)
            and obj is not Module
            and obj.name
            and obj.__module__.startswith(mod.__name__)
        ):
            found.append(obj)
    return found


def _short_error(exc: BaseException) -> str:
    return "".join(traceback.format_exception_only(type(exc), exc)).strip()


def discover_modules(
    plugin_dirs: list[str] | None = None,
) -> tuple[dict[str, type[Module]], dict[str, str]]:
    """Return ``(classes_by_name, errors_by_name)``.

    A module whose import fails (e.g. a missing optional dependency) is
    reported in ``errors`` instead of crashing the server.
    """
    classes: dict[str, type[Module]] = {}
    errors: dict[str, str] = {}

    def register(source: str, mod: ModuleType) -> None:
        for cls in _module_classes(mod):
            if cls.name in classes:
                log.warning("Duplicate module name %r in %s ignored", cls.name, source)
                continue
            classes[cls.name] = cls

    package = importlib.import_module(BUILTIN_PACKAGE)
    for info in pkgutil.iter_modules(package.__path__):
        if info.name.startswith("_"):
            continue
        try:
            mod = importlib.import_module(f"{BUILTIN_PACKAGE}.{info.name}")
        except Exception as exc:  # noqa: BLE001 - report any import problem
            errors[info.name] = _short_error(exc)
            log.warning("Module %r unavailable: %s", info.name, errors[info.name])
            continue
        register(info.name, mod)

    if plugin_dirs:
        if PLUGIN_PACKAGE not in sys.modules:
            pkg = ModuleType(PLUGIN_PACKAGE)
            pkg.__path__ = []  # namespace-like container for plugins
            sys.modules[PLUGIN_PACKAGE] = pkg
        for directory in plugin_dirs:
            base = Path(directory)
            if not base.is_dir():
                log.debug("Plugin directory %s does not exist", base)
                continue
            for path in sorted(base.iterdir()):
                if path.name.startswith(("_", ".")):
                    continue
                if path.is_dir() and (path / "__init__.py").exists():
                    stem, init, search = path.name, path / "__init__.py", [str(path)]
                elif path.suffix == ".py":
                    stem, init, search = path.stem, path, None
                else:
                    continue
                qualname = f"{PLUGIN_PACKAGE}.{stem}"
                try:
                    spec = importlib.util.spec_from_file_location(
                        qualname, init, submodule_search_locations=search
                    )
                    if spec is None or spec.loader is None:
                        raise ImportError(f"cannot load {path}")
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules[qualname] = mod
                    spec.loader.exec_module(mod)
                except Exception as exc:  # noqa: BLE001
                    sys.modules.pop(qualname, None)
                    errors[stem] = _short_error(exc)
                    log.warning("Plugin %s unavailable: %s", path, errors[stem])
                    continue
                register(str(path), mod)

    for name in list(errors):
        if name in classes:  # a later source provided it after all
            errors.pop(name)
    return classes, errors
