"""Downloading and caching blocklists on disk."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import aiohttp

from .filters import DomainSet, parse_list

log = logging.getLogger("raspbpi.adblock")

MAX_LIST_BYTES = 64 * 1024 * 1024


@dataclass
class SourceMeta:
    etag: str | None = None
    last_modified: str | None = None
    updated_at: float | None = None  # content last changed
    checked_at: float | None = None  # last successful check
    error: str | None = None
    domains: int = 0


class ListSource:
    def __init__(self, location: str, cache_dir: Path):
        self.location = location
        self.remote = location.startswith(("http://", "https://"))
        digest = hashlib.sha1(location.encode()).hexdigest()[:12]
        self.cache_file = cache_dir / f"{digest}.txt" if self.remote else Path(location).expanduser()
        self._meta_file = cache_dir / f"{digest}.meta.json"
        self.meta = SourceMeta()
        try:
            self.meta = SourceMeta(**json.loads(self._meta_file.read_text()))
        except (OSError, ValueError, TypeError):
            pass

    def save_meta(self) -> None:
        try:
            self._meta_file.write_text(json.dumps(asdict(self.meta)))
        except OSError as exc:
            log.warning("Cannot write %s: %s", self._meta_file, exc)

    def info(self) -> dict[str, Any]:
        return {"source": self.location, **asdict(self.meta), "cached": self.cache_file.exists()}

    async def refresh(self, session: aiohttp.ClientSession, force: bool = False) -> bool:
        """Download if changed. Returns True when new content was stored."""
        if not self.remote:
            self.meta.checked_at = time.time()
            self.meta.error = None if self.cache_file.exists() else "file not found"
            return True
        headers = {}
        if not force and self.cache_file.exists():
            if self.meta.etag:
                headers["If-None-Match"] = self.meta.etag
            if self.meta.last_modified:
                headers["If-Modified-Since"] = self.meta.last_modified
        try:
            async with session.get(self.location, headers=headers) as resp:
                if resp.status == 304:
                    self.meta.checked_at = time.time()
                    self.meta.error = None
                    return False
                resp.raise_for_status()
                chunks, size = [], 0
                async for chunk in resp.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > MAX_LIST_BYTES:
                        raise ValueError(f"list larger than {MAX_LIST_BYTES // 2**20} MiB")
                    chunks.append(chunk)
                etag = resp.headers.get("ETag")
                last_modified = resp.headers.get("Last-Modified")
        except (aiohttp.ClientError, TimeoutError, ValueError, OSError) as exc:
            self.meta.error = str(exc) or type(exc).__name__
            log.warning("Blocklist %s: download failed (%s), keeping cached copy", self.location, self.meta.error)
            return False
        tmp = self.cache_file.with_suffix(".tmp")
        tmp.write_bytes(b"".join(chunks))
        os.replace(tmp, self.cache_file)
        now = time.time()
        self.meta = SourceMeta(etag, last_modified, now, now, None, self.meta.domains)
        log.info("Blocklist %s: downloaded %d KiB", self.location, size // 1024)
        return True


class ListStore:
    def __init__(self, locations: list[str], cache_dir: Path):
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.sources = [ListSource(loc, cache_dir) for loc in locations]

    @property
    def last_checked(self) -> float:
        """Oldest successful check among remote sources (0 if never)."""
        remote = [s for s in self.sources if s.remote]
        if not remote:
            return time.time()
        return min((s.meta.checked_at or 0) for s in remote)

    async def refresh(self, force: bool = False) -> bool:
        timeout = aiohttp.ClientTimeout(total=180, sock_connect=20)
        changed = False
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            for source in self.sources:
                changed |= await source.refresh(session, force)
        for source in self.sources:
            source.save_meta()
        return changed

    def build(self) -> tuple[DomainSet, DomainSet]:
        """Parse all cached lists (CPU heavy: run in a thread)."""
        blocked: set[str] = set()
        exceptions: set[str] = set()
        for source in self.sources:
            try:
                text = source.cache_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                source.meta.domains = 0
                continue
            b, a = parse_list(text)
            del text
            source.meta.domains = len(b)
            blocked |= b
            exceptions |= a
        return DomainSet(blocked), DomainSet(exceptions)

    def info(self) -> list[dict[str, Any]]:
        return [s.info() for s in self.sources]
