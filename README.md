# raspbpi

[![tests](https://github.com/alex-antohi/raspbpi/actions/workflows/test.yml/badge.svg)](https://github.com/alex-antohi/raspbpi/actions/workflows/test.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)
![Raspberry Pi 3](https://img.shields.io/badge/Raspberry%20Pi-3-C51A4A)
![tests: pytest](https://img.shields.io/badge/tests-pytest-0A9EDC)
![license: MIT](https://img.shields.io/badge/license-MIT-green)

One Python process that turns a Raspberry Pi 3 into a home server: ad-block DNS, Discord music bot, alerts and a PWA dashboard.

## Screenshots

<img src="docs/screenshots/dashboard.jpg" width="300" alt="raspbpi dashboard on a phone, demo mode: ad block stats, modules and Pi health">

*The dashboard on a phone, in demo mode (`raspbpi serve --demo`).*

## Features

* Network-wide ad blocker (DNS server) with blocklists, allowlist and query log
* Discord music bot with queue, playlists, YouTube and SoundCloud support
* Pi health monitor: CPU temperature, memory, disk and power supply
* Grocery planner with CSV price list import and offline receipt scanning
* Phone alerts through ntfy
* Tidy Nook home page with separate data for each person
* Dashboard that installs as a phone app (PWA), in Romanian or English
* Prometheus-style `/metrics` endpoint
* Demo mode: try the dashboard on any laptop, no Pi needed
* Your own modules: drop in a Python file

## Tech stack

Python 3.11+, asyncio, aiohttp, dnslib, discord.py, yt-dlp, FFmpeg, Tesseract OCR, systemd.

## Modules

You can start and stop each module on its own from the web dashboard, the CLI or
the HTTP API. You add new modules by dropping in a Python file.

| Module | What it does |
|---|---|
| `adblock` | Network-wide ad blocker. It's a filtering DNS server (Pi-hole style): point your router at the Pi and ads/trackers are blocked on every device. |
| `music` | Discord music bot in the style of Groovy/Rythm: `/play`, queue, skip, loop, shuffle, seek, volume, and playlists from YouTube, SoundCloud, Bandcamp and more (yt-dlp + FFmpeg). |
| `sysinfo` | Pi health: CPU temperature, load, memory, disk, under-voltage/throttling. |
| `groceries` | Grocery planner: upload your price list (CSV), tap **+/−** to build a shopping list with a running total, then tick items off in the shop. |
| `notify` | Push notifications to your phone (ntfy app) when something goes wrong. |
| `tidynook` | [Tidy Nook](https://github.com/alex-antohi/tidy-nook), the cozy home page (links, ideas, watch later, radio), served from the Pi with an **Alice / Bob** choice and separate data per person. |
| *yours* | See [Writing a module](#writing-a-module). `examples/wakeonlan.py` is a ready-to-use example. |

Control it all from your **Android phone**: the dashboard installs as an app
(see [step 6](docs/INSTALL.md#6-control-it-from-your-android-phone)). The dashboard and phone
notifications are in **Romanian** by default; English is one tap away. Your own
data (grocery items, categories) is always shown as you wrote it.

## Architecture

Everything runs in **one process** (`raspbpi.service`). The module manager starts,
stops and supervises the modules. If one module crashes, it restarts with backoff
and the other modules keep running.

```mermaid
flowchart LR
    devices["Router and devices<br/>(DNS queries)"] -->|"UDP + TCP :53"| adblock
    phone["Phone (PWA)"] -->|"HTTP :8080"| web
    subgraph pi ["raspbpi: one Python asyncio process"]
        web["aiohttp dashboard<br/>+ HTTP API + /metrics"] --> manager["Module manager<br/>(start, stop, supervise)"]
        manager --> adblock["adblock<br/>DNS :53"]
        manager --> music["music<br/>Discord bot"]
        manager --> notify["notify"]
        manager --> others["sysinfo, groceries,<br/>tidynook :4321, yours"]
    end
    adblock -->|"allowed queries"| upstream["Upstream DNS<br/>1.1.1.1, 9.9.9.9"]
    notify -->|"push"| ntfy["ntfy server"]
    ntfy -.->|"alert"| phone
```

### Module lifecycle

The manager keeps one state per module. A crashed or failed module waits
5 s, then 10 s, 20 s and so on, up to 5 min, before the next try. The wait
resets after the module ran for 60 s. A `FatalModuleError` (bad config, no token)
is not retried: fix it, then start the module again.

```mermaid
stateDiagram-v2
    [*] --> stopped
    stopped --> starting: start (boot, dashboard, CLI)
    starting --> running: on_start() done
    starting --> failed: on_start() raised or timed out
    running --> failed: critical task crashed
    running --> stopping: stop or restart
    stopping --> stopped: on_stop() done
    failed --> starting: backoff timer ends, or manual start
    failed --> stopped: stop
```

## Quick start

### Try it without a Pi

Demo mode runs the dashboard on Windows, macOS or Linux with fake data. It needs
no root, opens no DNS port and never reads your real config.

```bash
git clone https://github.com/alex-antohi/raspbpi.git
cd raspbpi
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e .
raspbpi serve --demo                              # or: RASPBPI_DEMO=1 raspbpi serve
```

Open <http://127.0.0.1:8080/>. Add `--port 9090` if 8080 is busy.

In demo mode:

* `sysinfo` shows made-up sensors (temperature, CPU, memory, disk).
* `adblock` shows a made-up query log and blocked counts that keep growing.
* `groceries` works as usual. The music bot, ntfy alerts and Tidy Nook are off.
* The dashboard listens on `127.0.0.1` only. It has no code, and the power buttons are off.

### Install on the Pi

```bash
sudo apt install -y git
git clone https://github.com/alex-antohi/raspbpi.git
cd raspbpi
sudo ./install.sh
```

Then open `http://<pi-ip>:8080/` and enter the dashboard code the installer prints.
The full guide is in **[docs/INSTALL.md](docs/INSTALL.md)**: fixed IP, router
setup, Discord bot, phone app, notifications, grocery planner, Tidy Nook, and
troubleshooting.

## HTTP API

Send the dashboard code as `Authorization: Bearer <code>`. Endpoints return JSON,
except `/metrics`.

| Method | Path | What it does |
|---|---|---|
| `GET` | `/api/health` | Liveness check and version. No code needed. |
| `GET` | `/api/modules` | List all modules with state, uptime and status. |
| `GET` | `/api/modules/<name>` | One module, with the endpoints it offers. |
| `POST` | `/api/modules/<name>/start` | Start a module (remembered across reboots). |
| `POST` | `/api/modules/<name>/stop` | Stop a module (remembered across reboots). |
| `POST` | `/api/modules/<name>/restart` | Restart a module and re-read the config. |
| `*` | `/api/m/<name>/<path>` | Module endpoints. See [docs/API.md](docs/API.md). |
| `GET` | `/api/logs?after=&level=&module=` | Recent log lines. |
| `GET` | `/api/system` | Hostname, model, OS, uptimes. |
| `POST` | `/api/system/restart` | Restart the raspbpi service (systemd brings it back). |
| `POST` | `/api/system/reboot`, `/api/system/shutdown` | Reboot or power off the Pi (`web.allow_power`). |
| `GET` | `/api/notifications?limit=&since=&min_priority=` | Recent alerts. |
| `POST` | `/api/notifications` | Raise your own alert: `{"title", "message", "priority"}`. |
| `GET` | `/metrics` | Prometheus text metrics. Needs the code when one is set. |

Example: `curl -H "Authorization: Bearer $TOKEN" http://pi:8080/api/m/adblock/stats`

### Metrics

`GET /metrics` uses the Prometheus text format, with no extra dependency.
A metric is left out when its module is not running.

```text
raspbpi_dns_queries_total 7354
raspbpi_dns_blocked_queries_total 1683
raspbpi_cpu_temperature_celsius 45.8
raspbpi_uptime_seconds 4.647
raspbpi_module_restarts_total{module="adblock"} 0
raspbpi_module_up{module="adblock"} 1
```

Scrape it with a Prometheus job: `metrics_path: /metrics`, `authorization: {credentials: <code>}`.

## Writing a module

Drop a `.py` file in `/etc/raspbpi/modules/`, restart the service, and it shows up
in the dashboard, CLI and API. A module is a small class with `on_start`, `on_stop`,
`status` and `api_routes`. Background tasks that die are restarted with backoff.

```python
from raspbpi.core import Module, Route

class Hello(Module):
    name = "hello"
    description = "Says hello"

    async def on_start(self):
        self.log.info("hello")

    def api_routes(self):                # -> /api/m/hello/ping
        return [Route("GET", "ping", self._ping, "Say pong")]

    async def _ping(self, request):
        return {"pong": True}
```

The full guide, with config, tasks and rules of thumb, is in
[docs/WRITING_MODULES.md](docs/WRITING_MODULES.md). `examples/wakeonlan.py` is a
complete example.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest                                   # unit + integration tests
raspbpi serve --demo                     # or use a real config:
cp config.example.yaml config.yaml       # set port: 5353, web.port, data_dir: ./data
raspbpi -c config.yaml serve
```

Layout: `raspbpi/core/` (module system, manager, web API, metrics, CLI), `raspbpi/modules/`
(built-in modules), `raspbpi/demo.py` (demo mode), `raspbpi/web/index.html` (dashboard),
`deploy/` (systemd unit), `examples/` (plugin examples), `docs/`, `tests/`.

## Tests

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
python -m pytest -q
```

The suite runs on Linux, macOS and Windows. A few tests need Linux bind rules and
are skipped on Windows. GitHub Actions runs it on Python 3.11 and 3.12.

## License

MIT. See [LICENSE](LICENSE).
