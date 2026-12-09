"""Per-guild playback queue and loop.

The player talks to Discord only through a small *host* object (the cog),
which keeps it testable without a real voice connection.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import random
from typing import Any, Protocol

import discord

from .extractor import ExtractionError, Track

log = logging.getLogger("raspbpi.music")

FRAME_SECONDS = 0.02  # discord.opus.Encoder.FRAME_LENGTH (20 ms)


class LoopMode(str, enum.Enum):
    OFF = "off"
    TRACK = "track"
    QUEUE = "queue"


class TrackedSource(discord.PCMVolumeTransformer):  # type: ignore[type-arg]
    """Volume control + playback position (counts 20 ms frames)."""

    def __init__(self, original: discord.AudioSource, volume: float, offset: float = 0.0):
        super().__init__(original, volume=volume)  # type: ignore[arg-type]
        self.offset = offset
        self.frames = 0

    def read(self) -> bytes:
        data = super().read()
        if data:
            self.frames += 1
        return data

    @property
    def position(self) -> float:
        return self.offset + self.frames * FRAME_SECONDS


class TrackedOpusSource(discord.AudioSource):
    """FFmpeg already produced Opus: no Python-side encoding (light on a Pi).

    Volume is baked into the FFmpeg command, so changing it restarts the
    stream at the current position (``live_volume = False``).
    """

    live_volume = False

    def __init__(self, original: discord.AudioSource, volume: float, offset: float = 0.0):
        self.original = original
        self.volume = volume
        self.offset = offset
        self.frames = 0

    def read(self) -> bytes:
        data = self.original.read()
        if data:
            self.frames += 1
        return data

    def is_opus(self) -> bool:
        return True

    def cleanup(self) -> None:
        self.original.cleanup()

    @property
    def position(self) -> float:
        return self.offset + self.frames * FRAME_SECONDS


class VoiceLike(Protocol):
    def is_connected(self) -> bool: ...
    def is_playing(self) -> bool: ...
    def is_paused(self) -> bool: ...
    def play(self, source: Any, *, after: Any = None) -> None: ...
    def stop(self) -> None: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    async def disconnect(self, *, force: bool = False) -> None: ...


class PlayerHost(Protocol):
    def voice_client(self, guild_id: int) -> VoiceLike | None: ...
    async def resolve(self, track: Track, force: bool = False) -> None: ...
    def make_source(self, track: Track, offset: float, volume: float) -> TrackedSource: ...
    async def on_track_start(self, player: GuildPlayer, track: Track) -> None: ...
    async def on_track_error(self, player: GuildPlayer, track: Track, error: str) -> None: ...
    def on_idle(self, player: GuildPlayer) -> None: ...


class PlayerError(Exception):
    """A user-facing problem (bad index, nothing playing, ...)."""


class GuildPlayer:
    def __init__(
        self,
        host: PlayerHost,
        guild_id: int,
        *,
        volume: float = 0.5,
        idle_timeout: float = 300.0,
        max_queue: int = 500,
    ):
        self.host = host
        self.guild_id = guild_id
        self.queue: list[Track] = []
        self.current: Track | None = None
        self.source: TrackedSource | None = None
        self.loop_mode = LoopMode.OFF
        self.volume = volume
        self.idle_timeout = idle_timeout
        self.max_queue = max_queue
        self.text_channel_id: int | None = None
        self.np_message: Any = None
        self.closed = False
        self._queue_event = asyncio.Event()
        self._skip = False
        self._stop = False
        self._seek: float | None = None
        self._prefetch: asyncio.Task[None] | None = None
        self._task = asyncio.get_running_loop().create_task(self._run(), name=f"music-player-{guild_id}")

    # ---------------------------------------------------------- properties
    @property
    def voice(self) -> VoiceLike | None:
        return self.host.voice_client(self.guild_id)

    @property
    def position(self) -> float:
        return self.source.position if self.source is not None else 0.0

    @property
    def paused(self) -> bool:
        v = self.voice
        return bool(v and v.is_paused())

    @property
    def active(self) -> bool:
        return self.current is not None or bool(self.queue)

    # ---------------------------------------------------------------- queue
    def add(self, tracks: list[Track], *, front: bool = False) -> int:
        room = max(0, self.max_queue - len(self.queue))
        tracks = tracks[:room]
        if front:
            self.queue[0:0] = tracks
        else:
            self.queue.extend(tracks)
        if tracks:
            self._queue_event.set()
        return len(tracks)

    def _index(self, position: int) -> int:
        if not 1 <= position <= len(self.queue):
            raise PlayerError(f"Position must be between 1 and {len(self.queue)}." if self.queue else "The queue is empty.")
        return position - 1

    def remove(self, position: int) -> Track:
        return self.queue.pop(self._index(position))

    def move(self, src: int, dst: int) -> Track:
        track = self.queue.pop(self._index(src))
        dst_index = min(max(dst, 1), len(self.queue) + 1) - 1
        self.queue.insert(dst_index, track)
        return track

    def shuffle(self) -> None:
        if len(self.queue) < 2:
            raise PlayerError("Not enough tracks in the queue to shuffle.")
        random.shuffle(self.queue)

    def clear(self) -> int:
        n = len(self.queue)
        self.queue.clear()
        return n

    # -------------------------------------------------------------- control
    def _interrupt(self) -> None:
        voice = self.voice
        if voice is not None and (voice.is_playing() or voice.is_paused()):
            voice.stop()

    def skip(self) -> Track:
        if self.current is None:
            raise PlayerError("Nothing is playing.")
        track = self.current
        self._skip = True
        self._interrupt()
        return track

    def skip_to(self, position: int) -> Track:
        index = self._index(position)
        target = self.queue[index]
        if self.loop_mode is LoopMode.QUEUE:
            skipped, self.queue[:] = self.queue[:index], self.queue[index:]
            self.queue.extend(skipped)
        else:
            del self.queue[:index]
        if self.current is not None:
            self.skip()
        return target

    def seek(self, seconds: float) -> None:
        track = self.current
        if track is None or self.source is None:
            raise PlayerError("Nothing is playing.")
        if track.is_live:
            raise PlayerError("Can't seek in a live stream.")
        if track.duration and seconds >= track.duration:
            raise PlayerError("That's past the end of the track.")
        self._seek = max(0.0, seconds)
        self._interrupt()

    def stop(self) -> None:
        self.queue.clear()
        if self.current is not None:
            self._stop = True
            self._interrupt()

    def pause(self) -> None:
        voice = self.voice
        if voice is None or not voice.is_playing():
            raise PlayerError("Nothing is playing.")
        voice.pause()

    def resume(self) -> None:
        voice = self.voice
        if voice is None or not voice.is_paused():
            raise PlayerError("Playback isn't paused.")
        voice.resume()

    def set_volume(self, percent: int) -> None:
        self.volume = max(0, min(200, percent)) / 100
        if self.source is None:
            return
        if getattr(self.source, "live_volume", True):
            self.source.volume = self.volume
        elif self.current is not None and not self.current.is_live:
            self._seek = self.source.position  # restart here with the new volume
            self._interrupt()

    async def destroy(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.queue.clear()
        current = asyncio.current_task()
        for task in (self._task, self._prefetch):
            if task is not None and task is not current and not task.done():
                task.cancel()
        voice = self.voice
        if voice is not None:
            try:
                voice.stop()
                await voice.disconnect(force=True)
            except Exception:  # noqa: BLE001
                log.debug("Error while disconnecting", exc_info=True)

    # ----------------------------------------------------------------- loop
    async def _wait_for_queue(self) -> None:
        while not self.queue:
            self._queue_event.clear()
            await self._queue_event.wait()

    async def _run(self) -> None:
        while not self.closed:
            if not self.queue:
                try:
                    await asyncio.wait_for(self._wait_for_queue(), timeout=self.idle_timeout)
                except TimeoutError:
                    self.host.on_idle(self)
                    return
            track = self.queue.pop(0)
            try:
                await self._play(track)
            except asyncio.CancelledError:
                raise
            except ExtractionError as exc:
                await self.host.on_track_error(self, track, str(exc))
            except Exception as exc:  # noqa: BLE001
                log.exception("Playback error in guild %s", self.guild_id)
                await self.host.on_track_error(self, track, f"{type(exc).__name__}: {exc}")
            finally:
                self.current = None
                self.source = None
                self._skip = self._stop = False
                self._seek = None

    def _start_prefetch(self) -> None:
        if not self.queue or self.queue[0].fresh:
            return
        if self._prefetch is not None and not self._prefetch.done():
            return
        nxt = self.queue[0]

        async def _go() -> None:
            try:
                await self.host.resolve(nxt)
            except Exception:  # noqa: BLE001 - retried when it's its turn
                log.debug("Prefetch failed for %s", nxt.url, exc_info=True)

        self._prefetch = asyncio.get_running_loop().create_task(_go())

    async def _play(self, track: Track) -> None:
        offset = 0.0
        retried = False
        announce = True
        loop = asyncio.get_running_loop()
        while True:
            self.current = track
            await self.host.resolve(track)
            if self._skip or self._stop:  # skipped while we were resolving
                break
            voice = self.voice
            if voice is None or not voice.is_connected():
                self.queue.clear()
                return
            done = asyncio.Event()
            errors: list[Exception] = []

            def _after(error: Exception | None, _done: asyncio.Event = done) -> None:
                if error is not None:
                    errors.append(error)
                loop.call_soon_threadsafe(_done.set)

            source = self.host.make_source(track, offset, self.volume)
            self.source = source
            voice.play(source, after=_after)
            if announce:
                announce = False
                await self.host.on_track_start(self, track)
            self._start_prefetch()
            await done.wait()
            if errors:
                log.warning("Player error on %s: %s", track.url, errors[0])

            if self._stop:
                return
            if self._seek is not None:
                offset, self._seek = self._seek, None
                continue
            if self._skip:
                break
            if source.frames == 0:  # ffmpeg produced nothing: stale URL?
                if not retried:
                    retried = True
                    await self.host.resolve(track, force=True)
                    continue
                raise ExtractionError("the stream could not be played")
            if self.loop_mode is LoopMode.TRACK:
                offset, retried = 0.0, False
                continue
            break
        if self.loop_mode is LoopMode.QUEUE and not self._stop:
            self.add([track])

    # --------------------------------------------------------------- report
    def to_dict(self, queue_limit: int = 25) -> dict[str, Any]:
        return {
            "guild_id": str(self.guild_id),
            "current": self.current.to_dict() if self.current else None,
            "position": round(self.position, 1),
            "paused": self.paused,
            "loop": self.loop_mode.value,
            "volume": round(self.volume * 100),
            "queue_length": len(self.queue),
            "queue": [t.to_dict() for t in self.queue[:queue_limit]],
        }
