"""Configuration loading (YAML) with defaults and deep merging."""

from __future__ import annotations

import copy
import os
import re
import secrets
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG: dict[str, Any] = {
    "server": {
        # Where modules keep their state (caches, downloaded lists, ...).
        # Relative paths are resolved against the config file's directory.
        "data_dir": "./data",
        "log_level": "INFO",
        # Language of messages the Pi writes (phone notifications): "ro" or "en".
        # The dashboard has its own switch (System tab) per device.
        "language": "ro",
        # Extra directories scanned for third-party modules (*.py files or packages).
        "plugin_dirs": [],
    },
    "web": {
        "enabled": True,
        "host": "0.0.0.0",
        "port": 8080,
        # API token. Empty = no authentication (only OK on a trusted network).
        "token": "",
        # Allow rebooting / shutting down the Pi from the dashboard.
        "allow_power": True,
    },
    "modules": {},
}

CONFIG_SEARCH_PATHS = (Path("config.yaml"), Path("/etc/raspbpi/config.yaml"))


class ConfigError(Exception):
    pass


# Easy to read and type on a phone: no 0/o, 1/l/i look-alikes.
TOKEN_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_.\-]{4,64}$")


def new_token(length: int = 6) -> str:
    """A short dashboard code like "k7m4p2" (failed logins are rate-limited)."""
    return "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(length))


def set_web_token(path: Path, token: str) -> None:
    """Change ``web.token`` in the config file, keeping everything else as written."""
    if not TOKEN_RE.match(token):
        raise ConfigError("use 4-64 letters, digits, '-', '_' or '.'")
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    section, web_at = None, None
    for i, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():  # a top-level key such as "web:"
            section = line.split(":", 1)[0].strip()
            if section == "web":
                web_at = i
            continue
        m = re.match(r"""^(\s+token:[ \t]*)("[^"]*"|'[^']*'|[^\s#]*)(.*?)(\r?\n)?$""", line)
        if section == "web" and m:
            lines[i] = f'{m.group(1)}"{token}"{m.group(3)}{m.group(4) or ""}'
            break
    else:
        if web_at is None:
            lines += ["" if not lines or lines[-1].endswith("\n") else "\n", "web:\n"]
            web_at = len(lines) - 1
        lines.insert(web_at + 1, f'  token: "{token}"\n')
    # write in place so the file keeps its owner and permissions (root:raspbpi 640)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(lines))


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return a new dict: ``override`` merged recursively on top of ``base``."""
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def find_config_path(explicit: str | os.PathLike[str] | None = None) -> Path | None:
    if explicit:
        return Path(explicit)
    env = os.environ.get("RASPBPI_CONFIG")
    if env:
        return Path(env)
    for candidate in CONFIG_SEARCH_PATHS:
        if candidate.exists():
            return candidate
    return None


def load_config(path: Path | None) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    if path is not None:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"cannot read config file {path}: {exc}") from exc
        try:
            raw = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"{path}: top level must be a mapping")

    config = deep_merge(DEFAULT_CONFIG, raw)
    for section in ("server", "web", "modules"):
        if not isinstance(config.get(section), dict):
            raise ConfigError(f"'{section}' must be a mapping")
    for name, mod_cfg in config["modules"].items():
        if mod_cfg is None:
            config["modules"][name] = {}
        elif not isinstance(mod_cfg, dict):
            raise ConfigError(f"modules.{name} must be a mapping")

    base_dir = path.parent.resolve() if path is not None else Path.cwd()
    data_dir = Path(os.path.expanduser(str(config["server"]["data_dir"])))
    if not data_dir.is_absolute():
        data_dir = base_dir / data_dir
    config["server"]["data_dir"] = str(data_dir)

    plugin_dirs = []
    for entry in config["server"].get("plugin_dirs") or []:
        p = Path(os.path.expanduser(str(entry)))
        plugin_dirs.append(str(p if p.is_absolute() else base_dir / p))
    config["server"]["plugin_dirs"] = plugin_dirs
    return config
