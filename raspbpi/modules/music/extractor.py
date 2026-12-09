"""yt-dlp wrapper: search, playlists, and lazy stream URL resolution."""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import os
import re
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yt_dlp

log = logging.getLogger("raspbpi.music")

URL_RE = re.compile(r"^https?://", re.IGNORECASE)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
STREAM_URL_MAX_AGE = 1800  # seconds; YouTube URLs live ~6h, be conservative


class ExtractionError(Exception):
    pass


@dataclass(eq=False)
class Track:
    title: str
    url: str  # page URL, re-resolvable
    duration: int | None = None
    uploader: str | None = None
    thumbnail: str | None = None
    is_live: bool = False
    requester_id: int | None = None
    requester: str | None = None
    stream_url: str | None = None
    http_headers: dict[str, str] = field(default_factory=dict)
    resolved_at: float = 0.0
    _lock: asyncio.Lock | None = field(default=None, repr=False)

    @property
    def fresh(self) -> bool:
        return bool(self.stream_url) and time.time() - self.resolved_at < STREAM_URL_MAX_AGE

    @property
    def lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "url": self.url,
            "duration": self.duration,
            "uploader": self.uploader,
            "thumbnail": self.thumbnail,
            "is_live": self.is_live,
            "requester": self.requester,
        }


@dataclass
class SearchResult:
    tracks: list[Track]
    playlist: str | None = None


class _YdlLogger:
    def debug(self, msg: str) -> None:
        log.debug("yt-dlp: %s", msg)

    def info(self, msg: str) -> None:
        log.debug("yt-dlp: %s", msg)

    def warning(self, msg: str) -> None:
        log.warning("yt-dlp: %s", ANSI_RE.sub("", msg))

    def error(self, msg: str) -> None:
        log.debug("yt-dlp: %s", ANSI_RE.sub("", msg))  # also raised as DownloadError


def _clean_error(exc: Exception) -> str:
    text = ANSI_RE.sub("", str(exc)).strip()
    text = re.sub(r"^ERROR:\s*", "", text)
    text = re.sub(r"^\[[^\]]+\]\s*[\w-]+:\s*", "", text)  # "[youtube] abc123: ..."
    return text.splitlines()[0][:300] if text else type(exc).__name__


def _worker_init() -> None:
    """Runs once in each yt-dlp worker process: lower priority so audio wins the CPU."""
    try:
        os.nice(10)
    except (OSError, AttributeError):  # AttributeError: no os.nice on Windows
        pass


def _extract_in_worker(opts: dict[str, Any], query: str) -> tuple[str, Any]:
    """Run yt-dlp in a separate process (so it can't stall the audio thread).

    Returns ("ok", info) or ("err", message): plain data that pickles safely.
    """
    opts = dict(opts)
    opts["logger"] = _YdlLogger()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(query, download=False)
            return "ok", ydl.sanitize_info(info) if info else None
    except Exception as exc:  # noqa: BLE001 - yt-dlp can raise almost anything
        return "err", _clean_error(exc)


def _thumbnail(info: dict[str, Any]) -> str | None:
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbs = info.get("thumbnails") or []
    return thumbs[-1].get("url") if thumbs else None


def track_from_info(info: dict[str, Any]) -> Track:
    """Build a Track from a full or a flat (playlist entry) info dict."""
    full = "formats" in info or "requested_formats" in info
    page_url = info.get("webpage_url") or info.get("original_url")
    if not page_url:
        page_url = info.get("url") or ""
        if not URL_RE.match(page_url) and info.get("id") and (info.get("ie_key") or "").lower() == "youtube":
            page_url = f"https://www.youtube.com/watch?v={info['id']}"
    duration = info.get("duration")
    track = Track(
        title=info.get("title") or page_url,
        url=page_url,
        duration=int(duration) if duration else None,
        uploader=info.get("uploader") or info.get("channel"),
        thumbnail=_thumbnail(info),
        is_live=bool(info.get("is_live")) or info.get("live_status") == "is_live",
    )
    if full and info.get("url"):
        track.stream_url = info["url"]
        track.http_headers = dict(info.get("http_headers") or {})
        track.resolved_at = time.time()
    return track


class Extractor:
    def __init__(
        self,
        *,
        cache_dir: Path,
        search: str = "ytsearch",
        max_playlist: int = 100,
        force_ipv4: bool = True,
        cookies_file: str = "",
        js_runtimes: list[str] | None = None,
        extra_options: dict[str, Any] | None = None,
        workers: int = 2,
    ):
        self.search_prefix = search
        self.max_playlist = max_playlist
        self._workers = max(1, workers)
        self._executor: ProcessPoolExecutor | None = None
        opts: dict[str, Any] = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "skip_download": True,
            "socket_timeout": 15,
            "cachedir": str(cache_dir),
            "playlistend": max_playlist,
        }
        if force_ipv4:
            opts["source_address"] = "0.0.0.0"
        if cookies_file:
            opts["cookiefile"] = cookies_file
        if js_runtimes:
            opts["js_runtimes"] = {name: {} for name in js_runtimes}
        opts.update(extra_options or {})
        self.options = opts

    def _pool(self) -> ProcessPoolExecutor:
        if self._executor is None:
            # "spawn": a fresh interpreter, not a fork of the running bot (forking a
            # process with threads and an event loop is unsafe)
            self._executor = ProcessPoolExecutor(
                max_workers=self._workers,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_worker_init,
            )
        return self._executor

    def close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    async def _extract(self, query: str, *, flat: bool) -> dict[str, Any]:
        opts = dict(self.options)
        if flat:
            opts["extract_flat"] = "in_playlist"
        loop = asyncio.get_running_loop()
        try:
            status, info = await loop.run_in_executor(self._pool(), _extract_in_worker, opts, query)
        except BrokenProcessPool as exc:
            log.warning("yt-dlp worker died; starting a new one")
            self.close()
            raise ExtractionError("lookup process crashed, try again") from exc
        if status == "err":
            raise ExtractionError(info)
        if not info:
            raise ExtractionError("nothing found")
        return info

    async def search(self, query: str) -> SearchResult:
        query = query.strip().strip("<>")
        if not query:
            raise ExtractionError("empty query")
        if URL_RE.match(query):
            info = await self._extract(query, flat=True)
        else:
            info = await self._extract(f"{self.search_prefix}1:{query}", flat=False)
        if info.get("_type") == "playlist" or "entries" in info:
            entries = [e for e in (info.get("entries") or []) if e][: self.max_playlist]
            tracks = [track_from_info(e) for e in entries]
            tracks = [t for t in tracks if t.url]
            if not tracks:
                raise ExtractionError("nothing found")
            playlist = info.get("title") if URL_RE.match(query) else None
            return SearchResult(tracks, playlist)
        return SearchResult([track_from_info(info)])

    async def ensure_resolved(self, track: Track, force: bool = False) -> None:
        async with track.lock:
            if track.fresh and not force:
                return
            info = await self._extract(track.url, flat=False)
            if info.get("entries"):
                info = next((e for e in info["entries"] if e), info)
            if not info.get("url"):
                raise ExtractionError("no playable audio stream")
            fresh = track_from_info(info)
            track.stream_url = info["url"]
            track.http_headers = dict(info.get("http_headers") or {})
            track.resolved_at = time.time()
            track.duration = track.duration or fresh.duration
            track.thumbnail = track.thumbnail or fresh.thumbnail
            track.uploader = track.uploader or fresh.uploader
            track.is_live = fresh.is_live
            if track.title == track.url:
                track.title = fresh.title
