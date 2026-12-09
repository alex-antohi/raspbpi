"""Discord music bot (Groovy/Rythm style) powered by yt-dlp + FFmpeg."""

from __future__ import annotations

import asyncio
import os
import shutil
from typing import Any

import discord
from aiohttp import web
from discord.ext import commands

from ...core import ApiError, FatalModuleError, Module, NotConfiguredError, Route
from ...core.web import read_json
from .cog import MusicCog
from .extractor import ExtractionError, Extractor
from .player import LoopMode, PlayerError

INVITE_PERMISSIONS = discord.Permissions(
    view_channel=True,
    send_messages=True,
    embed_links=True,
    read_message_history=True,
    connect=True,
    speak=True,
    use_voice_activation=True,
)


def _load_opus() -> None:
    if discord.opus.is_loaded():
        return
    for name in ("opus", "libopus.so.0", "libopus.so"):
        try:
            discord.opus.load_opus(name)
            return
        except OSError:
            continue
    # discord.py also tries ctypes.util.find_library('opus') lazily on connect.


_DAVE_DEFAULT = None


def set_voice_encryption(enabled: bool, log: Any = None) -> None:
    """Offer (or not) Discord's DAVE end-to-end voice encryption to voice servers."""
    global _DAVE_DEFAULT
    from discord import voice_state

    cls = voice_state.VoiceConnectionState
    if _DAVE_DEFAULT is None:
        _DAVE_DEFAULT = cls.max_dave_protocol_version
    if enabled:
        cls.max_dave_protocol_version = _DAVE_DEFAULT
    else:
        cls.max_dave_protocol_version = property(lambda self: 0)
        if log is not None:
            log.warning("Voice encryption (DAVE) is off (modules.music.voice_encryption: false)")


def voice_diagnostics(vc: Any) -> dict[str, Any]:
    """How the bot's voice connection is encrypted (for "green ring, no sound")."""
    if vc is None:
        return {"connected": False}
    conn = getattr(vc, "_connection", None)
    session = getattr(conn, "dave_session", None)
    return {
        "connected": vc.is_connected(),
        "transport_encryption": getattr(vc, "mode", None),
        "e2ee_protocol": getattr(conn, "dave_protocol_version", None),
        "e2ee_session": session is not None,
        "e2ee_ready": bool(getattr(conn, "can_encrypt", False)),
        "e2ee_downgraded": getattr(conn, "dave_downgraded", None),
        "privacy_code": getattr(vc, "voice_privacy_code", None),
        "playing": vc.is_playing(),
    }


class MusicBot(commands.Bot):
    def __init__(self, module: MusicModule):
        cfg = module.config
        intents = discord.Intents.default()
        intents.message_content = bool(cfg["prefix_commands"])
        prefix = (
            commands.when_mentioned_or(cfg["prefix"]) if cfg["prefix_commands"] else commands.when_mentioned
        )
        super().__init__(
            command_prefix=prefix,
            intents=intents,
            help_command=None,
            activity=discord.Activity(type=discord.ActivityType.listening, name=cfg["status_text"]),
        )
        self.module = module
        self.cog: MusicCog | None = None

    async def setup_hook(self) -> None:
        self.cog = MusicCog(self, self.module)
        await self.add_cog(self.cog)
        if not self.module.config["sync_commands"]:
            return
        guild_ids = [int(g) for g in self.module.config.get("guild_ids") or []]
        try:
            if guild_ids:
                for gid in guild_ids:
                    guild = discord.Object(id=gid)
                    self.tree.copy_global_to(guild=guild)
                    synced = await self.tree.sync(guild=guild)
                    self.module.log.info("Synced %d slash commands to guild %s", len(synced), gid)
            else:
                synced = await self.tree.sync()
                self.module.log.info("Synced %d global slash commands", len(synced))
        except discord.HTTPException as exc:
            self.module.log.warning("Slash command sync failed: %s", exc)

    async def on_ready(self) -> None:
        assert self.user is not None
        self.module.log.info("Logged in as %s (id %s) in %d server(s)", self.user, self.user.id, len(self.guilds))
        self.module.log.info("Invite link: %s", self.invite_url)

    @property
    def invite_url(self) -> str | None:
        if self.user is None:
            return None
        return discord.utils.oauth_url(
            self.user.id, permissions=INVITE_PERMISSIONS, scopes=("bot", "applications.commands")
        )

    async def on_command_error(self, ctx: commands.Context[Any], error: Exception) -> None:  # type: ignore[override]
        if isinstance(error, commands.CommandNotFound):
            return
        if ctx.cog is None:
            self.module.log.error("Command error: %s", error, exc_info=error)


class MusicModule(Module):
    name = "music"
    description = "Discord music bot (YouTube, SoundCloud, Bandcamp, ... via yt-dlp)"
    start_timeout = 60.0
    default_config: dict[str, Any] = {
        "token": "",
        "prefix": "!",
        "prefix_commands": True,
        "sync_commands": True,
        "guild_ids": [],
        "status_text": "/play",
        "default_volume": 50,
        "max_queue": 500,
        "max_playlist": 100,
        "idle_timeout": 300,
        "alone_timeout": 60,
        "announce_tracks": True,
        "ffmpeg": "ffmpeg",
        "audio_mode": "opus",
        "voice_encryption": True,  # Discord's end-to-end voice encryption (DAVE); false = don't offer it  # "opus": FFmpeg encodes (light); "pcm": encode in Python (old way)
        "search": "ytsearch",
        "force_ipv4": True,
        "cookies_file": "",
        "js_runtimes": [],
        "ytdlp_options": {},
        "workers": 2,
    }

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.bot: MusicBot | None = None
        self.extractor: Extractor | None = None
        self.js_runtimes: list[str] = []

    async def on_start(self) -> None:
        cfg = self.config
        token = str(cfg["token"] or os.environ.get("DISCORD_TOKEN") or "").strip()
        if not token:
            raise NotConfiguredError("no Discord bot token yet: set modules.music.token (or DISCORD_TOKEN)")
        if not shutil.which(cfg["ffmpeg"]):
            raise FatalModuleError(f"ffmpeg not found ({cfg['ffmpeg']!r}): sudo apt install ffmpeg")
        _load_opus()
        set_voice_encryption(bool(cfg.get("voice_encryption", True)), self.log)

        self.js_runtimes = list(cfg["js_runtimes"]) or [rt for rt in ("deno", "node", "bun") if shutil.which(rt)]
        if not self.js_runtimes:
            self.log.warning(
                "No JavaScript runtime found (deno/node/bun): YouTube playback will likely fail. "
                "See README > Music bot > YouTube."
            )
        self.extractor = Extractor(
            cache_dir=self.data_dir / "yt-dlp-cache",
            search=str(cfg["search"]),
            max_playlist=int(cfg["max_playlist"]),
            force_ipv4=bool(cfg["force_ipv4"]),
            cookies_file=str(cfg["cookies_file"] or ""),
            js_runtimes=self.js_runtimes,
            extra_options=dict(cfg["ytdlp_options"] or {}),
            workers=int(cfg["workers"]),
        )

        self.bot = MusicBot(self)
        try:
            await self.bot.login(token)
        except discord.LoginFailure as exc:
            raise FatalModuleError("Discord rejected the bot token (LoginFailure)") from exc

        gateway = self.create_task(self._run_gateway(self.bot), name="discord-gateway")
        ready = asyncio.ensure_future(self.bot.wait_until_ready())
        try:
            done, _ = await asyncio.wait({gateway, ready}, timeout=45, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not ready.done():
                ready.cancel()
        if gateway in done:
            gateway.result()  # re-raise the connection error
        if ready not in done:
            self.log.warning("Discord gateway not ready yet; continuing to connect in the background")

    async def _run_gateway(self, bot: MusicBot) -> None:
        try:
            await bot.connect(reconnect=True)
        except discord.PrivilegedIntentsRequired as exc:
            raise FatalModuleError(
                "Discord refused the Message Content intent. Enable it in the Developer Portal "
                "(Bot > Privileged Gateway Intents) or set modules.music.prefix_commands: false"
            ) from exc

    async def on_stop(self) -> None:
        bot, self.bot = self.bot, None
        if bot is not None:
            if bot.cog is not None:
                for guild_id in list(bot.cog.players):
                    try:
                        await bot.cog.destroy_player(guild_id)
                    except Exception:  # noqa: BLE001
                        self.log.debug("Error leaving guild %s", guild_id, exc_info=True)
            await bot.close()
        if self.extractor is not None:
            self.extractor.close()
            self.extractor = None

    # -------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        bot = self.bot
        if bot is None:
            return {}
        latency = bot.latency
        return {
            "connected": bot.is_ready() and not bot.is_closed(),
            "user": str(bot.user) if bot.user else None,
            "servers": len(bot.guilds),
            "latency_ms": round(latency * 1000) if latency == latency and latency != float("inf") else None,
            "playing_in": sum(1 for p in (bot.cog.players.values() if bot.cog else []) if p.current),
            "invite_url": bot.invite_url,
            "js_runtimes": ", ".join(self.js_runtimes) or "none",
        }

    # ----------------------------------------------------------------- API
    def api_routes(self) -> list[Route]:
        return [
            Route("GET", "players", self._api_players, "What's playing in each server"),
            Route(
                "POST",
                "control",
                self._api_control,
                '{"guild_id": ..., "action": "skip|pause|resume|stop|leave|shuffle|clear'
                '|volume (value)|loop (mode)|remove (position)|skipto (position)|play (query)"}',
            ),
        ]

    async def _api_players(self, request: web.Request) -> dict[str, Any]:
        bot = self.bot
        if bot is None or bot.cog is None:
            return {"players": []}
        out = []
        for guild_id, player in bot.cog.players.items():
            guild = bot.get_guild(guild_id)
            vc = guild.voice_client if guild else None
            out.append(
                {
                    **player.to_dict(),
                    "guild": guild.name if guild else str(guild_id),
                    "channel": getattr(getattr(vc, "channel", None), "name", None),
                    "voice": voice_diagnostics(vc),
                }
            )
        return {"players": out}

    async def _api_control(self, request: web.Request) -> dict[str, Any]:
        bot = self.bot
        if bot is None or bot.cog is None:
            raise ApiError(409, "bot not ready")
        body = await read_json(request)
        try:
            guild_id = int(body.get("guild_id"))
        except (TypeError, ValueError):
            raise ApiError(400, "guild_id required") from None
        action = body.get("action")
        player = bot.cog.players.get(guild_id)
        if player is None or bot.cog.voice_client(guild_id) is None:
            raise ApiError(404, "the bot isn't in a voice channel there - start with /play in Discord")
        try:
            if action == "play":
                query = str(body.get("query") or "").strip()
                if not query:
                    raise ApiError(400, "query required")
                assert self.extractor is not None
                result = await self.extractor.search(query)
                for track in result.tracks:
                    track.requester = "dashboard"
                added = player.add(result.tracks)
                if not added:
                    raise ApiError(409, "the queue is full")
                return {**player.to_dict(), "added": added, "title": result.playlist or result.tracks[0].title}
            if action == "volume":
                player.set_volume(int(body.get("value", 50)))
            elif action == "loop":
                player.loop_mode = LoopMode(str(body.get("mode", "off")))
            elif action == "remove":
                player.remove(int(body.get("position", 0)))
            elif action == "skipto":
                player.skip_to(int(body.get("position", 0)))
            elif action == "clear":
                player.clear()
            elif action == "skip":
                player.skip()
            elif action == "pause":
                player.pause()
            elif action == "resume":
                player.resume()
            elif action == "stop":
                player.stop()
            elif action == "shuffle":
                player.shuffle()
            elif action == "leave":
                await bot.cog.destroy_player(guild_id)
                return {"ok": True}
            else:
                raise ApiError(400, f"unknown action {action!r}")
        except PlayerError as exc:
            raise ApiError(409, str(exc)) from None
        except ExtractionError as exc:
            raise ApiError(422, f"couldn't find that: {exc}") from None
        return player.to_dict()
