"""Discord commands (work as /slash commands and as prefix commands)."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import shlex
from typing import TYPE_CHECKING, Any, Literal, Optional

import discord
from discord import app_commands
from discord.ext import commands

from .extractor import ExtractionError, Track
from .player import GuildPlayer, LoopMode, PlayerError, TrackedOpusSource, TrackedSource

if TYPE_CHECKING:
    from . import MusicModule

log = logging.getLogger("raspbpi.music")

COLOR = discord.Color.blurple()
PAGE_SIZE = 10


class MusicError(commands.CommandError):
    """Shown to the user as-is."""


def fmt_time(seconds: float | None) -> str:
    if seconds is None:
        return "live"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_time(text: str) -> int:
    """'90', '1:30', '1:02:03', '1m30s', '2h' -> seconds."""
    text = text.strip().lower()
    if re.fullmatch(r"\d+(:\d{1,2}){0,2}", text):
        total = 0
        for part in text.split(":"):
            total = total * 60 + int(part)
        return total
    match = re.fullmatch(r"(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s?)?", text)
    if match and any(match.groups()):
        h, m, s = (int(g) if g else 0 for g in match.groups())
        return h * 3600 + m * 60 + s
    raise MusicError("Use a time like `1:30`, `90` or `1m30s`.")


def progress_bar(position: float, duration: int | None, width: int = 18) -> str:
    if not duration:
        return f"🔴 live · {fmt_time(position)}"
    filled = min(width - 1, int(width * position / duration))
    bar = "▬" * filled + "🔘" + "▬" * (width - filled - 1)
    return f"{bar} `{fmt_time(position)} / {fmt_time(duration)}`"


def track_line(track: Track) -> str:
    title = discord.utils.escape_markdown(track.title)[:80]
    return f"[{title}]({track.url}) `{fmt_time(track.duration)}`"


class MusicCog(commands.Cog, name="Music"):
    def __init__(self, bot: commands.Bot, module: MusicModule):
        self.bot = bot
        self.module = module
        self.cfg = module.config
        self.extractor = module.extractor
        self.players: dict[int, GuildPlayer] = {}
        self._alone: dict[int, asyncio.Task[None]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    # ------------------------------------------------------------- helpers
    async def cog_check(self, ctx: commands.Context[Any]) -> bool:  # type: ignore[override]
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    async def cog_unload(self) -> None:
        for guild_id in list(self.players):
            await self.destroy_player(guild_id)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def get_player(self, guild: discord.Guild) -> GuildPlayer:
        player = self.players.get(guild.id)
        if player is None or player.closed:
            player = GuildPlayer(
                self,
                guild.id,
                volume=int(self.cfg["default_volume"]) / 100,
                idle_timeout=float(self.cfg["idle_timeout"]),
                max_queue=int(self.cfg["max_queue"]),
            )
            self.players[guild.id] = player
        return player

    async def destroy_player(self, guild_id: int, *, announce: str | None = None) -> None:
        task = self._alone.pop(guild_id, None)
        if task is not None:
            task.cancel()
        player = self.players.pop(guild_id, None)
        if player is not None:
            if announce:
                await self._send(player, embed=discord.Embed(description=announce, color=COLOR))
            await self._delete_np(player)
            await player.destroy()
        else:
            guild = self.bot.get_guild(guild_id)
            if guild is not None and guild.voice_client is not None:
                await guild.voice_client.disconnect(force=True)

    async def _send(self, player: GuildPlayer, **kwargs: Any) -> discord.Message | None:
        if player.text_channel_id is None:
            return None
        channel = self.bot.get_channel(player.text_channel_id)
        if channel is None or not hasattr(channel, "send"):
            return None
        try:
            return await channel.send(**kwargs)  # type: ignore[union-attr]
        except discord.HTTPException as exc:
            log.debug("Cannot send to channel %s: %s", player.text_channel_id, exc)
            return None

    async def _delete_np(self, player: GuildPlayer) -> None:
        if player.np_message is not None:
            try:
                await player.np_message.delete()
            except discord.HTTPException:
                pass
            player.np_message = None

    def _voice_channel_of(self, ctx: commands.Context[Any]) -> discord.abc.Connectable:
        author = ctx.author
        if not isinstance(author, discord.Member) or author.voice is None or author.voice.channel is None:
            raise MusicError("Join a voice channel first.")
        return author.voice.channel

    async def _join(self, ctx: commands.Context[Any]) -> discord.VoiceClient:
        channel = self._voice_channel_of(ctx)
        assert ctx.guild is not None
        vc = ctx.guild.voice_client
        if isinstance(vc, discord.VoiceClient) and vc.is_connected():
            if vc.channel.id != channel.id:  # type: ignore[attr-defined]
                player = self.players.get(ctx.guild.id)
                if player is not None and player.active:
                    raise MusicError(f"I'm already playing in {vc.channel.mention}.")  # type: ignore[union-attr]
                await vc.move_to(channel)  # type: ignore[arg-type]
            return vc
        perms = channel.permissions_for(ctx.guild.me)  # type: ignore[attr-defined]
        if not (perms.connect and perms.speak):
            raise MusicError("I need the **Connect** and **Speak** permissions in that channel.")
        try:
            vc = await channel.connect(self_deaf=True, timeout=20)
        except (TimeoutError, discord.ClientException) as exc:
            raise MusicError(f"Couldn't join the voice channel ({exc or 'timeout'}).") from exc
        if isinstance(channel, discord.StageChannel):
            try:
                await ctx.guild.me.edit(suppress=False)
            except discord.HTTPException:
                pass
        return vc  # type: ignore[return-value]

    def _controlled_player(self, ctx: commands.Context[Any]) -> GuildPlayer:
        assert ctx.guild is not None
        vc = ctx.guild.voice_client
        if vc is None or not vc.is_connected():  # type: ignore[attr-defined]
            raise MusicError("I'm not in a voice channel.")
        author = ctx.author
        if not isinstance(author, discord.Member) or author.voice is None or author.voice.channel != vc.channel:
            raise MusicError("You need to be in my voice channel to do that.")
        return self.get_player(ctx.guild)

    async def _reply(self, ctx: commands.Context[Any], text: str, *, ephemeral: bool = False) -> None:
        await ctx.send(embed=discord.Embed(description=text, color=COLOR), ephemeral=ephemeral)

    # ---------------------------------------------------- PlayerHost methods
    def voice_client(self, guild_id: int) -> discord.VoiceClient | None:
        guild = self.bot.get_guild(guild_id)
        vc = guild.voice_client if guild is not None else None
        return vc if isinstance(vc, discord.VoiceClient) else None

    async def resolve(self, track: Track, force: bool = False) -> None:
        await self.extractor.ensure_resolved(track, force)

    def make_source(self, track: Track, offset: float, volume: float) -> TrackedSource | TrackedOpusSource:
        before = ["-nostdin"]
        if track.stream_url and track.stream_url.startswith("http"):
            before += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        if offset > 0:
            before += ["-ss", f"{offset:.2f}"]
        if track.http_headers:
            headers = "".join(f"{k}: {v}\r\n" for k, v in track.http_headers.items())
            before += ["-headers", headers]
        before_options = " ".join(shlex.quote(a) for a in before)
        if self.cfg.get("audio_mode", "opus") == "pcm":
            audio = discord.FFmpegPCMAudio(
                track.stream_url or track.url, executable=self.cfg["ffmpeg"],
                before_options=before_options, options="-vn -loglevel error",
            )
            return TrackedSource(audio, volume, offset)
        # FFmpeg decodes, sets the volume and encodes Opus itself (fast, native code)
        audio = discord.FFmpegOpusAudio(
            track.stream_url or track.url, executable=self.cfg["ffmpeg"], bitrate=128,
            before_options=before_options, options=f"-vn -loglevel error -compression_level 5 -af volume={volume:.2f}",
        )
        return TrackedOpusSource(audio, volume, offset)

    async def on_track_start(self, player: GuildPlayer, track: Track) -> None:
        if not self.cfg["announce_tracks"]:
            return
        embed = discord.Embed(title="Now playing", description=track_line(track), color=COLOR)
        if track.requester:
            embed.set_footer(text=f"Requested by {track.requester}")
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        await self._delete_np(player)
        player.np_message = await self._send(player, embed=embed)

    async def on_track_error(self, player: GuildPlayer, track: Track, error: str) -> None:
        log.warning("Cannot play %s: %s", track.url, error)
        await self._send(
            player,
            embed=discord.Embed(
                description=f"⚠️ Couldn't play {track_line(track)}\n`{error[:300]}`",
                color=discord.Color.red(),
            ),
        )

    def on_idle(self, player: GuildPlayer) -> None:
        self._spawn(
            self.destroy_player(player.guild_id, announce="👋 Nothing left to play, leaving the channel.")
        )

    # ------------------------------------------------------------ listeners
    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        guild = member.guild
        if self.bot.user is not None and member.id == self.bot.user.id:
            if after.channel is None and guild.id in self.players:
                await self.destroy_player(guild.id)  # kicked / disconnected
            return
        vc = guild.voice_client
        channel = getattr(vc, "channel", None)
        if channel is None or guild.id not in self.players:
            return
        humans = [m for m in channel.members if not m.bot]
        if humans:
            task = self._alone.pop(guild.id, None)
            if task is not None:
                task.cancel()
        elif guild.id not in self._alone:
            self._alone[guild.id] = asyncio.get_running_loop().create_task(self._leave_when_alone(guild.id))

    async def _leave_when_alone(self, guild_id: int) -> None:
        try:
            await asyncio.sleep(float(self.cfg["alone_timeout"]))
        except asyncio.CancelledError:
            return
        self._alone.pop(guild_id, None)
        await self.destroy_player(guild_id, announce="👋 Everyone left, so did I.")

    async def cog_command_error(self, ctx: commands.Context[Any], error: Exception) -> None:  # type: ignore[override]
        if isinstance(error, (commands.HybridCommandError, commands.CommandInvokeError)):
            error = error.original  # type: ignore[assignment]
        if isinstance(error, app_commands.CommandInvokeError):
            error = error.original
        if isinstance(error, (MusicError, PlayerError)):
            message = str(error)
        elif isinstance(error, ExtractionError):
            message = f"⚠️ {error}"
        elif isinstance(error, commands.NoPrivateMessage):
            message = "Music commands only work in a server."
        elif isinstance(error, (commands.UserInputError, app_commands.TransformerError)):
            message = f"{error}\nUsage: `{ctx.clean_prefix}{ctx.command.qualified_name} {ctx.command.signature}`" if ctx.command else str(error)
        elif isinstance(error, commands.CheckFailure):
            message = "You can't use that command here."
        else:
            log.error("Command %s failed", ctx.command, exc_info=error)
            message = "Something went wrong, check the server logs."
        try:
            await ctx.send(embed=discord.Embed(description=message, color=discord.Color.red()), ephemeral=True)
        except discord.HTTPException:
            pass

    # -------------------------------------------------------------- commands
    async def _enqueue(self, ctx: commands.Context[Any], query: str, *, front: bool) -> None:
        await ctx.defer()
        await self._join(ctx)
        assert ctx.guild is not None
        player = self.get_player(ctx.guild)
        player.text_channel_id = ctx.channel.id
        result = await self.extractor.search(query)
        for track in result.tracks:
            track.requester_id = ctx.author.id
            track.requester = ctx.author.display_name
        was_idle = not player.active
        added = player.add(result.tracks, front=front)
        if not added:
            raise MusicError(f"The queue is full ({player.max_queue} tracks).")
        if result.playlist or len(result.tracks) > 1:
            name = discord.utils.escape_markdown(result.playlist or "playlist")
            note = f" (queue limit reached, {len(result.tracks) - added} skipped)" if added < len(result.tracks) else ""
            await self._reply(ctx, f"📃 Queued **{added}** tracks from **{name}**{note}")
        elif was_idle:
            await self._reply(ctx, f"▶️ {track_line(result.tracks[0])}")
        else:
            position = 1 if front else len(player.queue)
            await self._reply(ctx, f"➕ Queued {track_line(result.tracks[0])} at **#{position}**")

    @commands.hybrid_command(name="play", aliases=["p"], description="Play a song/playlist: search words or a URL")
    @app_commands.describe(query="Song name, or a YouTube / SoundCloud / Bandcamp / ... URL")
    async def play(self, ctx: commands.Context[Any], *, query: str) -> None:
        await self._enqueue(ctx, query, front=False)

    @commands.hybrid_command(name="playnext", aliases=["pn", "playtop", "pt"], description="Put a song at the top of the queue")
    @app_commands.describe(query="Song name or URL")
    async def playnext(self, ctx: commands.Context[Any], *, query: str) -> None:
        await self._enqueue(ctx, query, front=True)

    @commands.hybrid_command(name="join", aliases=["summon"], description="Join your voice channel")
    async def join(self, ctx: commands.Context[Any]) -> None:
        vc = await self._join(ctx)
        assert ctx.guild is not None
        self.get_player(ctx.guild).text_channel_id = ctx.channel.id
        await self._reply(ctx, f"👋 Joined {vc.channel.mention}")  # type: ignore[union-attr]

    @commands.hybrid_command(name="skip", aliases=["s", "next", "fs"], description="Skip the current song")
    async def skip(self, ctx: commands.Context[Any]) -> None:
        track = self._controlled_player(ctx).skip()
        await self._reply(ctx, f"⏭️ Skipped {track_line(track)}")

    @commands.hybrid_command(name="skipto", aliases=["jump"], description="Skip to a position in the queue")
    @app_commands.describe(position="Queue position (see /queue)")
    async def skipto(self, ctx: commands.Context[Any], position: int) -> None:
        track = self._controlled_player(ctx).skip_to(position)
        await self._reply(ctx, f"⏭️ Jumping to {track_line(track)}")

    @commands.hybrid_command(name="pause", description="Pause playback")
    async def pause(self, ctx: commands.Context[Any]) -> None:
        self._controlled_player(ctx).pause()
        await self._reply(ctx, "⏸️ Paused")

    @commands.hybrid_command(name="resume", aliases=["unpause"], description="Resume playback")
    async def resume(self, ctx: commands.Context[Any]) -> None:
        self._controlled_player(ctx).resume()
        await self._reply(ctx, "▶️ Resumed")

    @commands.hybrid_command(name="stop", description="Stop playing and clear the queue")
    async def stop(self, ctx: commands.Context[Any]) -> None:
        self._controlled_player(ctx).stop()
        await self._reply(ctx, "⏹️ Stopped and cleared the queue")

    @commands.hybrid_command(name="leave", aliases=["dc", "disconnect"], description="Leave the voice channel")
    async def leave(self, ctx: commands.Context[Any]) -> None:
        self._controlled_player(ctx)
        assert ctx.guild is not None
        await self.destroy_player(ctx.guild.id)
        await self._reply(ctx, "👋 Bye!")

    @commands.hybrid_command(name="queue", aliases=["q"], description="Show the queue")
    @app_commands.describe(page="Page number")
    async def queue(self, ctx: commands.Context[Any], page: int = 1) -> None:
        assert ctx.guild is not None
        player = self.players.get(ctx.guild.id)
        if player is None or not player.active:
            raise MusicError("The queue is empty. Add something with `/play`.")
        pages = max(1, math.ceil(len(player.queue) / PAGE_SIZE))
        page = min(max(1, page), pages)
        start = (page - 1) * PAGE_SIZE
        lines = []
        if player.current is not None:
            lines.append(f"**Now:** {track_line(player.current)}\n")
        for i, track in enumerate(player.queue[start : start + PAGE_SIZE], start=start + 1):
            who = f" · {discord.utils.escape_markdown(track.requester)}" if track.requester else ""
            lines.append(f"`{i}.` {track_line(track)}{who}")
        if not player.queue:
            lines.append("*Nothing queued after this.*")
        total = sum(t.duration or 0 for t in player.queue)
        embed = discord.Embed(title="Queue", description="\n".join(lines), color=COLOR)
        embed.set_footer(
            text=f"Page {page}/{pages} · {len(player.queue)} tracks · {fmt_time(total)} · loop: {player.loop_mode.value}"
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="nowplaying", aliases=["np", "current"], description="Show the current song")
    async def nowplaying(self, ctx: commands.Context[Any]) -> None:
        assert ctx.guild is not None
        player = self.players.get(ctx.guild.id)
        if player is None or player.current is None:
            raise MusicError("Nothing is playing.")
        track = player.current
        embed = discord.Embed(title="Now playing", description=track_line(track), color=COLOR)
        embed.add_field(name="Progress", value=progress_bar(player.position, track.duration), inline=False)
        embed.add_field(name="Volume", value=f"{round(player.volume * 100)}%")
        embed.add_field(name="Loop", value=player.loop_mode.value)
        if player.paused:
            embed.add_field(name="State", value="⏸️ paused")
        if track.requester:
            embed.set_footer(text=f"Requested by {track.requester}")
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="volume", aliases=["vol", "v"], description="Show or set the volume (0-200)")
    @app_commands.describe(level="Volume in percent, 0-200")
    async def volume(self, ctx: commands.Context[Any], level: Optional[commands.Range[int, 0, 200]] = None) -> None:
        if level is None:
            assert ctx.guild is not None
            player = self.players.get(ctx.guild.id)
            current = round(player.volume * 100) if player else int(self.cfg["default_volume"])
            await self._reply(ctx, f"🔊 Volume is **{current}%**")
            return
        self._controlled_player(ctx).set_volume(level)
        await self._reply(ctx, f"🔊 Volume set to **{level}%**")

    @commands.hybrid_command(name="loop", aliases=["repeat", "l"], description="Loop: off, track or queue")
    @app_commands.describe(mode="off / track / queue (empty = cycle)")
    async def loop(self, ctx: commands.Context[Any], mode: Optional[Literal["off", "track", "queue"]] = None) -> None:
        player = self._controlled_player(ctx)
        if mode is None:
            order = [LoopMode.OFF, LoopMode.TRACK, LoopMode.QUEUE]
            player.loop_mode = order[(order.index(player.loop_mode) + 1) % len(order)]
        else:
            player.loop_mode = LoopMode(mode)
        icons = {LoopMode.OFF: "➡️ Loop off", LoopMode.TRACK: "🔂 Looping this track", LoopMode.QUEUE: "🔁 Looping the queue"}
        await self._reply(ctx, icons[player.loop_mode])

    @commands.hybrid_command(name="shuffle", description="Shuffle the queue")
    async def shuffle(self, ctx: commands.Context[Any]) -> None:
        player = self._controlled_player(ctx)
        player.shuffle()
        await self._reply(ctx, f"🔀 Shuffled {len(player.queue)} tracks")

    @commands.hybrid_command(name="remove", aliases=["rm"], description="Remove a song from the queue")
    @app_commands.describe(position="Queue position (see /queue)")
    async def remove(self, ctx: commands.Context[Any], position: int) -> None:
        track = self._controlled_player(ctx).remove(position)
        await self._reply(ctx, f"🗑️ Removed {track_line(track)}")

    @commands.hybrid_command(name="move", aliases=["mv"], description="Move a song to another queue position")
    @app_commands.describe(source="Current position", target="New position")
    async def move(self, ctx: commands.Context[Any], source: int, target: int) -> None:
        player = self._controlled_player(ctx)
        track = player.move(source, target)
        await self._reply(ctx, f"↕️ Moved {track_line(track)} to **#{player.queue.index(track) + 1}**")

    @commands.hybrid_command(name="clear", description="Clear the queue (keeps the current song)")
    async def clear(self, ctx: commands.Context[Any]) -> None:
        n = self._controlled_player(ctx).clear()
        await self._reply(ctx, f"🧹 Removed {n} tracks from the queue")

    @commands.hybrid_command(name="seek", description="Jump to a time in the current song")
    @app_commands.describe(position="Time like 1:30, 90 or 1m30s")
    async def seek(self, ctx: commands.Context[Any], position: str) -> None:
        seconds = parse_time(position)
        self._controlled_player(ctx).seek(seconds)
        await self._reply(ctx, f"⏩ Seeking to `{fmt_time(seconds)}`")

    @commands.hybrid_command(name="help", description="List the music commands")
    async def help(self, ctx: commands.Context[Any]) -> None:
        prefix = self.cfg["prefix"] if self.cfg["prefix_commands"] else "/"
        lines = []
        for command in self.get_commands():
            aliases = f" ({', '.join(command.aliases)})" if command.aliases and self.cfg["prefix_commands"] else ""
            usage = f" {command.signature}" if command.signature else ""
            lines.append(f"`{prefix}{command.name}{usage}`{aliases} - {command.description}")
        embed = discord.Embed(title="🎵 Music commands", description="\n".join(lines), color=COLOR)
        embed.set_footer(text="Slash commands work too: type / in the chat")
        await ctx.send(embed=embed, ephemeral=True)
