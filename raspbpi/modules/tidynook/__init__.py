"""Tidy Nook on the Pi: the cozy home page (links, ideas, watch later, radio),
with a "who's using it?" choice (Alice / Bob) and separate data per person.

Serves the unchanged Tidy Nook front end (``public/`` from the tidy-nook repo,
put in ``app_dir`` by install.sh) on its own port and implements the same small
API as its ``server.js``:

    GET/PUT /api/data       the person's data (alice.json / bob.json)
    GET     /api/music      audio files in the music folder
    GET     /music/<file>   stream one (with seeking)
    GET     /api/oembed     YouTube title lookup

The person is picked in the browser (remembered per device) and sent as the
``nook_user`` cookie.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from ...core import Module, NotConfiguredError
from ...core.net import lan_addresses

STATIC = Path(__file__).resolve().parent / "static"
AUDIO = {".mp3", ".m4a", ".ogg", ".opus", ".wav", ".flac", ".aac", ".webm"}
MAX_DATA = 5 * 1024 * 1024
YOUTUBE_RE = re.compile(r"^https://(www\.)?(youtube\.com|youtu\.be)/")
APP_TAG_RE = re.compile(r"""<script\s+src=["']app\.js["']\s*>\s*</script>""", re.IGNORECASE)
NO_STORE = {"Cache-Control": "no-store"}


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")


def inside(base: Path, rel: str) -> Path | None:
    """``base/rel`` if it stays inside ``base`` (no ../ escapes)."""
    target = (base / rel).resolve()
    return target if target == base or base in target.parents else None


class TidyNookModule(Module):
    name = "tidynook"
    description = "Tidy Nook home page: links, ideas, watch later, radio, per person"
    default_config: dict[str, Any] = {
        "enabled": True,  # stays "waiting for setup" until install.sh has fetched Tidy Nook
        "app_dir": "/opt/tidy-nook",  # tidy-nook checkout (its public/ folder is served)
        "host": "0.0.0.0",
        "port": 4321,
        "users": ["Alice", "Bob"],
        "music_dir": "",  # default: <data dir>/music  (drop mp3/m4a/... files here)
    }

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._runner: web.AppRunner | None = None
        self._session: aiohttp.ClientSession | None = None

    # ----------------------------------------------------------- lifecycle
    async def on_start(self) -> None:
        cfg = self.config
        app_dir = Path(str(cfg["app_dir"])).expanduser()
        public = app_dir / "public" if (app_dir / "public" / "index.html").exists() else app_dir
        if not (public / "index.html").exists():
            raise NotConfiguredError(f"Tidy Nook files not found in {app_dir} - run install.sh to fetch them")
        self.public = public.resolve()
        self.users = [str(u) for u in cfg["users"] if slug(u)]
        if not self.users:
            raise NotConfiguredError("modules.tidynook.users is empty")
        self.music = Path(str(cfg["music_dir"] or self.data_dir / "music")).expanduser().resolve()
        self.music.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "users").mkdir(parents=True, exist_ok=True)

        app = web.Application(client_max_size=MAX_DATA + 1024)
        app.router.add_get("/", self._index)
        app.router.add_get("/index.html", self._index)
        app.router.add_get("/_nook/user.js", self._user_js)
        app.router.add_get("/_nook/manifest.webmanifest", self._manifest)
        app.router.add_get("/_nook/{name}", self._nook_static)
        app.router.add_get("/api/data", self._get_data)
        app.router.add_put("/api/data", self._put_data)
        app.router.add_get("/api/music", self._list_music)
        app.router.add_get("/api/oembed", self._oembed)
        app.router.add_get("/music/{path:.+}", self._music_file)
        app.router.add_get("/{path:.+}", self._static)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, str(cfg["host"]), int(cfg["port"]))
        try:
            await site.start()
        except OSError:
            await self._runner.cleanup()
            self._runner = None
            raise
        self.port = int(self._runner.addresses[0][1])  # the real port (tests use 0)
        self.log.info("Tidy Nook on http://%s:%d/ for %s", (lan_addresses() or ["localhost"])[0], self.port, ", ".join(self.users))

    async def on_stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    def status(self) -> dict[str, Any]:
        host = (lan_addresses() or ["localhost"])[0]
        return {"address": f"http://{host}:{self.port}/", "port": self.port, "users": ", ".join(self.users)}

    # -------------------------------------------------------------- pages
    async def _index(self, request: web.Request) -> web.Response:
        html = (self.public / "index.html").read_text(encoding="utf-8")
        html, swapped = APP_TAG_RE.subn('<script src="/_nook/user.js"></script>', html, count=1)
        if not swapped:  # unexpected page layout: still ask who's using it, before anything else
            html = html.replace("</body>", '<script src="/_nook/user.js"></script></body>', 1)
            self.log.warning("index.html has no <script src=\"app.js\">; the person picker may load late")
        head = ('<link rel="manifest" href="/_nook/manifest.webmanifest">'
                '<meta name="theme-color" content="#f6efe3">'
                '<link rel="apple-touch-icon" href="/_nook/icon-192.png">')
        html = html.replace("</head>", head + "</head>", 1)
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})

    async def _user_js(self, request: web.Request) -> web.Response:
        script = (STATIC / "user.js").read_text(encoding="utf-8")
        script = re.sub(r"/\*USERS\*/.*?/\*END\*/", json.dumps(self.users), script, count=1)
        return web.Response(text=script, content_type="application/javascript", headers={"Cache-Control": "no-cache"})

    async def _manifest(self, request: web.Request) -> web.Response:
        manifest = {
            "name": "Tidy Nook", "short_name": "Tidy Nook", "id": "/", "start_url": "/", "scope": "/",
            "display": "standalone", "background_color": "#f6efe3", "theme_color": "#f6efe3",
            "icons": [
                {"src": "/_nook/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "/_nook/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                {"src": "/_nook/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            ],
        }
        return web.json_response(manifest, content_type="application/manifest+json")

    async def _nook_static(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        if not re.fullmatch(r"[\w.-]+\.png", name) or not (STATIC / name).exists():
            raise web.HTTPNotFound()
        return web.FileResponse(STATIC / name)

    async def _static(self, request: web.Request) -> web.StreamResponse:
        target = inside(self.public, request.match_info["path"])
        if target is None:
            raise web.HTTPForbidden()
        if not target.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(target, headers={"Cache-Control": "no-cache"})

    # ---------------------------------------------------------------- data
    def _user_file(self, request: web.Request) -> Path:
        who = request.cookies.get("nook_user", "")
        if who not in {slug(u) for u in self.users}:
            raise web.HTTPBadRequest(text=json.dumps({"error": "pick who is using Tidy Nook first"}), content_type="application/json")
        return self.data_dir / "users" / f"{who}.json"

    async def _get_data(self, request: web.Request) -> web.Response:
        path = self._user_file(request)
        if not path.exists():
            return web.json_response(None, headers=NO_STORE)
        return web.Response(text=path.read_text(encoding="utf-8"), content_type="application/json", headers=NO_STORE)

    async def _put_data(self, request: web.Request) -> web.Response:
        path = self._user_file(request)
        body = await request.text()
        if len(body.encode()) > MAX_DATA:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_DATA, actual_size=len(body))
        try:
            json.loads(body)
        except ValueError:
            raise web.HTTPBadRequest(text='{"error": "not JSON"}', content_type="application/json") from None
        tmp = path.with_suffix(".tmp")
        tmp.write_text(body, encoding="utf-8")
        if path.exists():
            os.replace(path, path.with_suffix(".json.bak"))
        os.replace(tmp, path)
        return web.json_response({"ok": True}, headers=NO_STORE)

    # --------------------------------------------------------------- music
    async def _list_music(self, request: web.Request) -> web.Response:
        files = sorted(
            (p.relative_to(self.music).as_posix() for p in self.music.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO),
            key=str.lower,
        )
        return web.json_response(files, headers=NO_STORE)

    async def _music_file(self, request: web.Request) -> web.StreamResponse:
        target = inside(self.music, request.match_info["path"])
        if target is None:
            raise web.HTTPForbidden()
        if not target.is_file() or target.suffix.lower() not in AUDIO:
            raise web.HTTPNotFound()
        return web.FileResponse(target)  # handles Range requests (seeking)

    async def _oembed(self, request: web.Request) -> web.Response:
        target = request.query.get("url", "")
        if not YOUTUBE_RE.match(target):
            return web.json_response({"error": "bad url"}, status=400)
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=6))
        api = "https://www.youtube.com/oembed"
        for _ in range(3):
            try:
                async with self._session.get(api, params={"format": "json", "url": target}) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        return web.json_response({"title": data.get("title"), "author": data.get("author_name")})
                    if resp.status in (400, 401, 404):  # private / removed
                        break
            except (aiohttp.ClientError, TimeoutError, ValueError):
                pass
        return web.json_response({})
