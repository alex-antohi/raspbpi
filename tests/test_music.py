import asyncio
import shutil
import subprocess
import time

import discord
import pytest

from raspbpi.core import FatalModuleError
from raspbpi.modules.music import MusicBot, MusicModule
from raspbpi.modules.music.cog import MusicCog, MusicError, fmt_time, parse_time, progress_bar
from raspbpi.modules.music.extractor import ExtractionError, Track, track_from_info
from raspbpi.modules.music.player import GuildPlayer, LoopMode, PlayerError, TrackedSource


# ---------------------------------------------------------------- helpers
def test_time_helpers():
    assert parse_time("90") == 90
    assert parse_time("1:30") == 90
    assert parse_time("1:02:03") == 3723
    assert parse_time("1m30s") == 90
    assert parse_time("2h") == 7200
    with pytest.raises(MusicError):
        parse_time("soon")
    assert fmt_time(3723) == "1:02:03" and fmt_time(65) == "1:05" and fmt_time(None) == "live"
    assert "1:00 / 2:00" in progress_bar(60, 120)


def test_track_from_flat_and_full_info():
    flat = track_from_info({"_type": "url", "ie_key": "Youtube", "id": "abc", "url": "abc", "title": "Song", "duration": 61.0})
    assert flat.url == "https://www.youtube.com/watch?v=abc" and flat.duration == 61 and not flat.fresh
    full = track_from_info(
        {"webpage_url": "https://x/y", "title": "T", "formats": [], "url": "https://cdn/stream", "http_headers": {"A": "b"}}
    )
    assert full.fresh and full.stream_url == "https://cdn/stream" and full.http_headers == {"A": "b"}


# ------------------------------------------------------------ fake voice
class FakeSource:
    def __init__(self, track, offset, volume):
        self.track, self.offset, self.volume, self.frames = track, offset, volume, 0

    @property
    def position(self):
        return self.offset + self.frames * 0.02


class FakeVoice:
    def __init__(self):
        self.connected = True
        self.source = None
        self.after = None
        self.paused = False
        self.played = []

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self.source is not None and not self.paused

    def is_paused(self):
        return self.source is not None and self.paused

    def play(self, source, *, after=None):
        assert self.source is None, "already playing"
        self.source, self.after, self.paused = source, after, False
        self.played.append((source.track.title, source.offset))

    def _end(self, frames):
        src, after = self.source, self.after
        src.frames = frames
        self.source = self.after = None
        after(None)

    def finish(self, frames=500):
        self._end(frames)

    def stop(self):
        if self.source is not None:
            self._end(self.source.frames or 1)

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    async def disconnect(self, *, force=False):
        self.connected = False


class FakeHost:
    def __init__(self):
        self.voice = FakeVoice()
        self.started, self.errors, self.forced = [], [], []
        self.idle = False
        self.unplayable = set()

    def voice_client(self, guild_id):
        return self.voice

    async def resolve(self, track, force=False):
        if track.title in self.unplayable:
            raise ExtractionError("video unavailable")
        if force:
            self.forced.append(track.title)
        if force or not track.fresh:
            track.stream_url, track.resolved_at = "http://stream/" + track.title, time.time()

    def make_source(self, track, offset, volume):
        return FakeSource(track, offset, volume)

    async def on_track_start(self, player, track):
        self.started.append(track.title)

    async def on_track_error(self, player, track, error):
        self.errors.append((track.title, error))

    def on_idle(self, player):
        self.idle = True


async def until(cond, timeout=2.0):
    for _ in range(int(timeout / 0.005)):
        if cond():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not met")


def tracks(*names):
    return [Track(title=n, url=f"https://example/{n}", duration=200) for n in names]


@pytest.fixture
async def setup():
    host = FakeHost()
    player = GuildPlayer(host, 1, idle_timeout=0.3)
    yield host, player
    await player.destroy()


async def test_queue_plays_in_order_then_idles(setup):
    host, player = setup
    player.add(tracks("a", "b"))
    await until(lambda: host.voice.played == [("a", 0.0)])
    host.voice.finish()
    await until(lambda: host.voice.played[-1] == ("b", 0.0))
    assert player.current.title == "b" and not player.queue
    host.voice.finish()
    await until(lambda: player.current is None)
    await until(lambda: host.idle)
    assert host.started == ["a", "b"]


async def test_loop_track_and_queue(setup):
    host, player = setup
    player.add(tracks("a", "b"))
    await until(lambda: host.voice.source is not None)
    player.loop_mode = LoopMode.TRACK
    host.voice.finish()
    await until(lambda: len(host.voice.played) == 2)
    assert host.voice.played[-1] == ("a", 0.0)
    assert host.started == ["a"]  # repeat isn't re-announced

    player.loop_mode = LoopMode.QUEUE
    host.voice.finish()
    await until(lambda: host.voice.played[-1] == ("b", 0.0))
    assert [t.title for t in player.queue] == ["a"]
    player.skip()  # skipping in queue-loop still keeps the track in rotation
    await until(lambda: host.voice.played[-1] == ("a", 0.0) and len(host.voice.played) == 4)
    assert [t.title for t in player.queue] == ["b"]


async def test_seek_skip_stop(setup):
    host, player = setup
    player.add(tracks("a", "b", "c"))
    await until(lambda: host.voice.source is not None)
    player.seek(30)
    await until(lambda: host.voice.played[-1] == ("a", 30))
    with pytest.raises(PlayerError):
        player.seek(500)
    player.skip_to(2)  # jump over b
    await until(lambda: host.voice.played[-1] == ("c", 0.0))
    player.add(tracks("d"))
    player.stop()
    await until(lambda: player.current is None)
    assert not player.queue and host.voice.source is None


async def test_pause_volume_and_queue_edits(setup):
    host, player = setup
    player.add(tracks("a", "b", "c", "d"))
    await until(lambda: host.voice.source is not None)
    player.pause()
    assert player.paused
    player.resume()
    assert not player.paused
    player.set_volume(150)
    assert host.voice.source.volume == 1.5
    assert player.move(3, 1).title == "d"
    assert [t.title for t in player.queue] == ["d", "b", "c"]
    assert player.remove(2).title == "b"
    with pytest.raises(PlayerError):
        player.remove(9)
    assert player.clear() == 2


async def test_bad_tracks_are_reported_and_skipped(setup):
    host, player = setup
    host.unplayable.add("bad")
    player.add(tracks("bad", "silent", "good"))
    await until(lambda: host.voice.played and host.voice.played[-1][0] == "silent")
    host.voice.finish(frames=0)  # ffmpeg produced nothing -> refresh URL and retry once
    await until(lambda: len(host.voice.played) == 2)
    assert host.forced == ["silent"]
    host.voice.finish(frames=0)
    await until(lambda: host.voice.played[-1][0] == "good")
    assert [e[0] for e in host.errors] == ["bad", "silent"]


async def test_disconnected_voice_clears_queue(setup):
    host, player = setup
    host.voice.connected = False
    player.add(tracks("a", "b"))
    await until(lambda: not player.queue and player.current is None)
    assert host.voice.played == []


# --------------------------------------------------- real audio pipeline
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_ffmpeg_source_counts_frames(tmp_path):
    wav = tmp_path / "tone.wav"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(wav)], check=True
    )
    source = TrackedSource(discord.FFmpegPCMAudio(str(wav)), volume=0.5, offset=10)
    frames = 0
    while source.read():
        frames += 1
    source.cleanup()
    assert 45 <= frames <= 55  # ~1 s of 20 ms frames
    assert abs(source.position - 11.0) < 0.15


# ------------------------------------------------------------- bot wiring
def _module(tmp_path, **cfg):
    module = MusicModule(None, {**MusicModule.default_config, **cfg}, tmp_path)
    return module


async def test_commands_register_as_slash_and_prefix(tmp_path):
    module = _module(tmp_path)
    module.extractor = None
    bot = MusicBot(module)
    await bot.add_cog(MusicCog(bot, module))
    slash = {c.name for c in bot.tree.get_commands()}
    prefix = {c.name for c in bot.commands}
    expected = {"play", "playnext", "skip", "skipto", "pause", "resume", "stop", "leave", "queue",
                "nowplaying", "volume", "loop", "shuffle", "remove", "move", "clear", "seek", "join", "help"}
    assert expected <= slash and expected <= prefix
    payloads = [c.to_dict(bot.tree) for c in bot.tree.get_commands()]  # validates option types
    loop_cmd = next(p for p in payloads if p["name"] == "loop")
    assert [c["value"] for c in loop_cmd["options"][0]["choices"]] == ["off", "track", "queue"]
    assert bot.get_command("p").name == "play"
    await bot.close()


async def test_missing_token_is_fatal(tmp_path, monkeypatch):
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    with pytest.raises(FatalModuleError, match="token"):
        await _module(tmp_path, token="").on_start()


# ------------------------------------------------- dashboard control API
class _Req:
    def __init__(self, body):
        self._body, self.can_read_body = body, True

    async def json(self):
        return self._body


async def test_control_api_from_phone(tmp_path):
    from types import SimpleNamespace

    from raspbpi.core import ApiError
    from raspbpi.modules.music.extractor import SearchResult

    host = FakeHost()
    player = GuildPlayer(host, 7, idle_timeout=5)

    class FakeExtractor:
        async def search(self, query):
            if query == "nothing":
                raise ExtractionError("nothing found")
            return SearchResult(tracks(query))

    module = _module(tmp_path)
    module.extractor = FakeExtractor()
    module.bot = SimpleNamespace(cog=SimpleNamespace(players={7: player}, voice_client=lambda gid: host.voice))
    try:
        r = await module._api_control(_Req({"guild_id": "7", "action": "play", "query": "song one"}))
        assert r["added"] == 1 and r["title"] == "song one"
        await until(lambda: host.voice.played == [("song one", 0.0)])
        assert player.current.requester == "dashboard"

        await module._api_control(_Req({"guild_id": 7, "action": "play", "query": "song two"}))
        await module._api_control(_Req({"guild_id": 7, "action": "volume", "value": 120}))
        assert player.volume == 1.2
        await module._api_control(_Req({"guild_id": 7, "action": "loop", "mode": "queue"}))
        assert player.loop_mode is LoopMode.QUEUE
        await module._api_control(_Req({"guild_id": 7, "action": "remove", "position": 1}))
        assert not player.queue

        with pytest.raises(ApiError) as err:
            await module._api_control(_Req({"guild_id": 7, "action": "play", "query": "nothing"}))
        assert err.value.status == 422
        with pytest.raises(ApiError) as err:
            await module._api_control(_Req({"guild_id": 8, "action": "skip"}))
        assert err.value.status == 404
        with pytest.raises(ApiError) as err:
            await module._api_control(_Req({"guild_id": 7, "action": "remove", "position": 5}))
        assert err.value.status == 409
    finally:
        await player.destroy()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_ffmpeg_opus_source(tmp_path):
    from raspbpi.modules.music.player import TrackedOpusSource

    wav = tmp_path / "tone.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(wav)], check=True)
    src = TrackedOpusSource(discord.FFmpegOpusAudio(str(wav), options="-af volume=1.50"), 1.5, offset=5)
    packets = []
    while (p := src.read()):
        packets.append(p)
    src.cleanup()
    assert src.is_opus() and 45 <= len(packets) <= 55 and all(len(p) > 3 for p in packets)
    assert abs(src.position - 6.0) < 0.15


async def test_volume_change_restarts_opus_stream(setup):
    host, player = setup

    class OpusFake(FakeSource):
        live_volume = False

    host.make_source = lambda track, offset, volume: OpusFake(track, offset, volume)
    player.add(tracks("a"))
    await until(lambda: host.voice.source is not None)
    host.voice.source.frames = 500  # 10 s in
    player.set_volume(150)
    await until(lambda: len(host.voice.played) == 2)
    assert host.voice.played[-1] == ("a", 10.0) and host.voice.source.volume == 1.5


def test_voice_encryption_toggle():
    from discord import voice_state

    from raspbpi.modules.music import set_voice_encryption

    probe = object.__new__(voice_state.VoiceConnectionState)
    set_voice_encryption(False)
    assert probe.max_dave_protocol_version == 0
    set_voice_encryption(True)
    assert probe.max_dave_protocol_version >= 1


def test_worker_returns_errors_as_plain_data(tmp_path):
    from raspbpi.modules.music.extractor import _extract_in_worker

    status, msg = _extract_in_worker(
        {"quiet": True, "skip_download": True, "socket_timeout": 3, "cachedir": str(tmp_path)},
        "https://127.0.0.1:9/nothing-here",
    )
    assert status == "err" and isinstance(msg, str) and msg


async def test_extract_runs_in_a_separate_process(tmp_path):
    from raspbpi.modules.music.extractor import ExtractionError, Extractor

    ex = Extractor(cache_dir=tmp_path, workers=1)
    try:
        with pytest.raises(ExtractionError):
            await ex.search("https://127.0.0.1:9/nothing-here")
        assert ex._executor is not None
    finally:
        ex.close()
