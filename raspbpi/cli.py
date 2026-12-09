"""Command line: run the server or control a running one.

    raspbpi serve                     run the server (what systemd starts)
    raspbpi list                      show all modules and their state
    raspbpi status adblock            detailed status of one module
    raspbpi start|stop|restart music  control a module
    raspbpi api m/adblock/stats       call any API endpoint (GET)
    raspbpi api m/adblock/pause -d '{"minutes": 5}'   (POST with JSON)
    raspbpi notify "Backup done" "42 GB copied"         push an alert to your phone
    sudo raspbpi token random         new short dashboard code (or: sudo raspbpi token mycode)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any

from .core.config import ConfigError, find_config_path, load_config, new_token, set_web_token


def _fmt_uptime(seconds: int | None) -> str:
    if seconds is None:
        return "-"
    d, rem = divmod(int(seconds), 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}d{h}h"
    if h:
        return f"{h}h{m}m"
    return f"{m}m{s}s"


class Client:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def request(self, method: str, path: str, body: Any = None) -> Any:
        url = f"{self.base_url}/api/{path.lstrip('/')}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            try:
                message = json.loads(exc.read()).get("error", exc.reason)
            except ValueError:
                message = exc.reason
            raise SystemExit(f"error: {message} (HTTP {exc.code})") from None
        except urllib.error.URLError as exc:
            raise SystemExit(
                f"error: cannot reach raspbpi at {self.base_url} ({exc.reason}). Is it running?"
            ) from None


def _client_from_args(args: argparse.Namespace) -> Client:
    url, token = args.url, args.token
    if url is None or token is None:
        try:
            config = load_config(find_config_path(args.config))
        except ConfigError as exc:
            raise SystemExit(f"error: {exc}") from None
        web = config["web"]
        if url is None:
            host = web.get("host", "127.0.0.1")
            if host in ("0.0.0.0", "::", ""):
                host = "127.0.0.1"
            if ":" in host:
                host = f"[{host}]"
            url = f"http://{host}:{web.get('port', 8080)}"
        if token is None:
            token = str(web.get("token") or "")
    return Client(url, token)


def _print_table(modules: list[dict[str, Any]]) -> None:
    rows = [("MODULE", "STATE", "BOOT", "UPTIME", "INFO")]
    for m in modules:
        info = m.get("error") or m.get("description") or ""
        if m.get("next_restart_in") is not None:
            info = f"retry in {m['next_restart_in']}s - {info}"
        boot = "-" if m["state"] == "unavailable" else ("on" if m.get("enabled") else "off")
        rows.append((m["name"], m["state"], boot, _fmt_uptime(m.get("uptime")), info))
    widths = [max(len(str(r[i])) for r in rows) for i in range(4)]
    for r in rows:
        print("  ".join(str(c).ljust(w) for c, w in zip(r[:4], widths)), r[4])


def _token_command(args: argparse.Namespace) -> int:
    path = find_config_path(args.config)
    if path is None or not path.exists():
        print("error: no config file found (use -c /etc/raspbpi/config.yaml)", file=sys.stderr)
        return 2
    try:
        current = str(load_config(path)["web"].get("token") or "")
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not args.new:
        print(current or "(no code: the dashboard is open to everyone on your network)")
        return 0
    token = new_token() if args.new == "random" else args.new
    try:
        set_web_token(path, token)
    except PermissionError:
        print(f"error: can't write {path}: run it with sudo", file=sys.stderr)
        return 1
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Dashboard code is now: {token}")
    # The web server reads the code at startup: restart the service if we can.
    if os.path.isdir("/run/systemd/system") and shutil.which("systemctl") and os.geteuid() == 0:
        if subprocess.run(["systemctl", "is-active", "--quiet", "raspbpi"]).returncode == 0:
            subprocess.run(["systemctl", "restart", "raspbpi"], check=False)
            print("raspbpi restarted. Enter the new code once on each phone.")
            return 0
    print("Restart raspbpi to use it: sudo systemctl restart raspbpi")
    return 0


def main(argv: list[str] | None = None) -> int:
    def add_common(p: argparse.ArgumentParser, default: Any) -> None:
        # accepted both before and after the sub-command
        p.add_argument("-c", "--config", default=default,
                       help="config file (default: $RASPBPI_CONFIG, ./config.yaml, /etc/raspbpi/config.yaml)")
        p.add_argument("--url", default=default, help="server URL for client commands (default: from config)")
        p.add_argument("--token", default=default, help="API token for client commands (default: from config)")

    parser = argparse.ArgumentParser(prog="raspbpi", description="Modular Raspberry Pi home server")
    add_common(parser, None)
    common = argparse.ArgumentParser(add_help=False)
    add_common(common, argparse.SUPPRESS)
    parser.add_argument("--demo", action="store_true", help="same as 'serve --demo'")
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("serve", parents=[common], help="run the server in the foreground")
    p.add_argument("--demo", action="store_true", default=argparse.SUPPRESS,
                   help="try it on any laptop: fake sensors and DNS data, no Pi hardware (or set RASPBPI_DEMO=1)")
    p.add_argument("--port", type=int, default=None, help="dashboard port (default: web.port from the config)")
    sub.add_parser("list", parents=[common], help="list modules")
    p = sub.add_parser("status", parents=[common], help="show status (all modules or one)")
    p.add_argument("module", nargs="?")
    for action in ("start", "stop", "restart"):
        p = sub.add_parser(action, parents=[common], help=f"{action} a module")
        p.add_argument("module")
    p = sub.add_parser("token", parents=[common], help="show or change the dashboard code (changing needs sudo)")
    p.add_argument("new", nargs="?", help="'random' for a new short code, or the code you want; omit to show it")
    p = sub.add_parser("notify", parents=[common], help="send an alert to your phone (via the notify module)")
    p.add_argument("title")
    p.add_argument("message", nargs="?", default="")
    p.add_argument("-p", "--priority", type=int, default=3, choices=range(1, 6), help="1 min .. 3 default .. 5 urgent")
    p = sub.add_parser("api", parents=[common], help="call an API path, e.g. 'm/adblock/stats'")
    p.add_argument("path")
    p.add_argument("-d", "--data", help="JSON body (switches to POST)")
    p.add_argument("-X", "--method", help="HTTP method override")
    args = parser.parse_args(argv)
    if args.command is None:
        if not args.demo:
            parser.error("a command is required (or use --demo)")
        args.command = "serve"

    if args.command == "serve":
        from .core.server import run
        from .demo import demo_requested

        demo = demo_requested(args.demo)
        try:
            return asyncio.run(run(find_config_path(args.config), demo=demo, port=getattr(args, "port", None)))
        except ConfigError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            return 0

    if args.command == "token":
        return _token_command(args)

    client = _client_from_args(args)
    if args.command == "list" or (args.command == "status" and not args.module):
        _print_table(client.request("GET", "modules")["modules"])
    elif args.command == "status":
        print(json.dumps(client.request("GET", f"modules/{args.module}"), indent=2))
    elif args.command in ("start", "stop", "restart"):
        info = client.request("POST", f"modules/{args.module}/{args.command}")
        _print_table([info])
    elif args.command == "notify":
        client.request("POST", "notifications", {"title": args.title, "message": args.message, "priority": args.priority, "source": "cli"})
        print("sent")
    elif args.command == "api":
        body = json.loads(args.data) if args.data else None
        method = args.method or ("POST" if body is not None else "GET")
        print(json.dumps(client.request(method.upper(), args.path, body), indent=2))
    return 0
