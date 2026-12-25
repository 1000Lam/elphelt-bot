"""Music: /play, /music and the player."""
import asyncio
import importlib.util
import os
import random
import shutil
import time
import traceback
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import tasks

from core import BASE_DIR, BaseView, add_stats, bot, can_hear, error_embed, quietly, send_error, user_embed

MUSIC_SITES = ("youtube.com", "youtu.be", "soundcloud.com")
MAX_QUEUE = 50
MUSIC_IDLE = 180  # Seconds with an empty queue before leaving
REMOVE_TIMEOUT = 60  # Seconds before the remove menu closes
MUSIC_ALONE = 15  # Seconds without listeners before leaving
STREAM_MAX_AGE = 3600  # Seconds before a livestream link is refreshed
MAX_SONG_LENGTH = 3 * 3600  # Seconds
MUSIC_CACHE = os.path.join(BASE_DIR, "music_cache")
MUSIC_CACHE_LIMIT = 2 * 1024 ** 3  # 2 GB, then the oldest songs are deleted
MUSIC_CACHE_MAX_AGE = 3 * 3600  # Seconds between full clears
MUSIC_CACHE_MAX_SONGS = 100  # More than this also triggers a full clear
YTDL_OPTIONS = {
    # Prefer good Opus, which Discord plays as is. SoundCloud's Opus is low quality, so use its AAC
    "format": "bestaudio[acodec=opus][abr>=70]/bestaudio[acodec!=opus]/bestaudio/best",
    "noplaylist": True,
    "playlist_items": "1",
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,
    "socket_timeout": 10,
    "outtmpl": "%(title).80B [%(extractor)s-%(id)s].%(ext)s",
    "js_runtimes": {"deno": {}, "node": {}},  # YouTube needs one of these
}
music_players = {}  # Guild ID -> MusicPlayer
music_lock = asyncio.Lock()  # One /play joins at a time
music_cache_cleared = None  # When the cache was last cleared
music_downloads = {}  # Song key -> running download


def missing_music_parts():
    missing = [
        package for module, package in (("yt_dlp", "yt-dlp"), ("nacl", "PyNaCl"), ("davey", "davey"))
        if importlib.util.find_spec(module) is None
    ]
    return missing + ([] if shutil.which("ffmpeg") else ["FFmpeg"])


def format_length(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


@dataclass
class Track:
    title: str
    url: str
    info: dict  # From yt-dlp, needed for downloading
    duration: int | None
    thumbnail: str | None
    uploader: str
    requester: discord.Member
    fetched: float = field(default_factory=time.monotonic)
    queue_id: str = field(default_factory=lambda: uuid.uuid4().hex)  # The same song can be queued twice

    @property
    def key(self):
        return f"[{self.info['extractor']}-{self.info['id']}]"  # Also ends the file name

    @property
    def live(self):
        return bool(self.info.get("is_live"))

    @property
    def link(self):
        title = self.title if len(self.title) <= 80 else self.title[:79] + "…"
        title = discord.utils.escape_markdown(title.replace("[", "(").replace("]", ")"))
        return f"[{title}]({self.url})"

    @property
    def length(self):
        if self.live:
            return "🔴 Live"
        return format_length(self.duration) if self.duration else "Unknown"


def extract_info(target):
    """Look up a song. Blocking."""
    import yt_dlp  # Optional, and slow to import
    with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ytdl:
        info = ytdl.extract_info(target, download=False)
    if info and "entries" in info:  # Search results
        info = next(iter(info["entries"]), None)
    return info


async def fetch_track(query, requester):
    """Find a song by link or name. ValueErrors are shown to the user."""
    query = query.strip()
    if "://" in query:
        host = (urlparse(query).hostname or "").lower()
        if not query.lower().startswith(("http://", "https://")) or not any(
            host == site or host.endswith("." + site) for site in MUSIC_SITES
        ):
            raise ValueError("I can only play YouTube and SoundCloud links. You can also type a song name.")
        target = query
    else:
        target = f"ytsearch1:{query}"

    try:
        info = await asyncio.wait_for(asyncio.to_thread(extract_info, target), timeout=45)
    except asyncio.TimeoutError:
        raise ValueError("That song took too long to load. Please try again.")
    except Exception as e:
        print(f"Could not load song {query!r}: {e}")
        raise ValueError("I couldn't load that song. It may be private, blocked or age-restricted.")
    if not info or not info.get("url"):
        raise ValueError("I couldn't find that song. Try different words or paste a link.")
    if not info.get("is_live") and (info.get("duration") or 0) > MAX_SONG_LENGTH:
        raise ValueError(f"That's too long. I can play songs up to {MAX_SONG_LENGTH // 3600} hours.")

    return Track(
        title=info.get("title") or "Unknown title",
        url=info.get("webpage_url") or query,
        info=info,
        duration=info.get("duration"),
        thumbnail=info.get("thumbnail"),
        uploader=info.get("uploader") or "Unknown",
        requester=requester,
    )


def cached_songs():
    """Finished downloads, ignoring any other files."""
    os.makedirs(MUSIC_CACHE, exist_ok=True)
    return [
        file for file in os.scandir(MUSIC_CACHE)
        if file.is_file() and os.path.splitext(file.name)[0].endswith("]") and " [" in file.name
        and not file.name.endswith((".part", ".ytdl"))
    ]


def find_cached_song(key):
    for file in cached_songs():
        if os.path.splitext(file.name)[0].endswith(key):
            os.utime(file.path)  # Mark as recently played
            return file.path
    return None


def trim_music_cache(keep):
    """Delete the oldest songs until the cache fits its limit."""
    files = sorted(cached_songs(), key=lambda file: os.stat(file.path).st_mtime)
    total = sum(os.stat(file.path).st_size for file in files)
    for file in files:
        if total <= MUSIC_CACHE_LIMIT:
            break
        if file.path == keep:
            continue
        size = os.stat(file.path).st_size
        try:
            os.remove(file.path)
            total -= size
        except OSError:
            pass  # In use


def clear_music_cache():
    """Delete all songs except those playing, up next or downloading."""
    in_use = set(music_downloads)
    for player in music_players.values():
        in_use.update(track.key for track in [player.current, *player.queue[:1]] if track)

    os.makedirs(MUSIC_CACHE, exist_ok=True)
    unfinished = [
        file for file in os.scandir(MUSIC_CACHE)
        if file.is_file() and " [" in file.name and "]." in file.name and file.name.endswith((".part", ".ytdl"))
    ]
    deleted = 0
    for file in cached_songs() + unfinished:
        if any(key in file.name for key in in_use):
            continue
        try:
            os.remove(file.path)
            deleted += 1
        except OSError:
            pass  # In use
    if deleted:
        print(f"🧹 Cleared {deleted} files from the music cache")


@tasks.loop(minutes=1)
async def music_cache_task():
    """Clear the cache at startup, every few hours, and when it has too many songs."""
    global music_cache_cleared
    now = time.monotonic()
    if (
        music_cache_cleared is None or now - music_cache_cleared >= MUSIC_CACHE_MAX_AGE
        or len(cached_songs()) > MUSIC_CACHE_MAX_SONGS
    ):
        clear_music_cache()
        music_cache_cleared = now


def download_file(track):
    """Download a song and return its path. Blocking."""
    import yt_dlp
    with yt_dlp.YoutubeDL({**YTDL_OPTIONS, "paths": {"home": MUSIC_CACHE}}) as ytdl:
        try:
            ytdl.process_ie_result(dict(track.info), download=True)
        except yt_dlp.utils.DownloadError:  # The link expired, so get a new one
            ytdl.extract_info(track.url, download=True)
    path = find_cached_song(track.key)
    if path:
        trim_music_cache(keep=path)
    return path


async def get_song_file(track):
    """Path to the song, downloading it if needed."""
    path = find_cached_song(track.key)
    if path and track.key not in music_downloads:
        return path

    task = music_downloads.get(track.key)
    if not task:
        task = music_downloads[track.key] = asyncio.create_task(asyncio.to_thread(download_file, track))
        task.add_done_callback(lambda _: music_downloads.pop(track.key, None))
    try:
        path = await asyncio.wait_for(asyncio.shield(task), timeout=300)
    except asyncio.TimeoutError:
        raise ValueError(f"**{track.link}** took too long to download, so I skipped it.")
    except Exception as e:
        print(f"Could not download {track.url}: {e}")
        path = None
    if not path:
        raise ValueError(f"I couldn't download **{track.link}**, so I skipped it.")
    return path


def has_audio(source):
    """Check for audio after the headers. Blocking."""
    packet = source.read()
    while packet.startswith((b"OpusHead", b"OpusTags")):
        packet = source.read()
    return bool(packet)


class MusicPlayer:
    """Plays one server's queue."""

    def __init__(self, guild, text_channel):
        self.guild = guild
        self.text_channel = text_channel
        self.queue = []
        self.current = None
        self.loop = False
        self.skipped = False
        self.ends_at = None  # Clock time when the current song ends, if known
        self.paused_at = None
        self.closed = False
        self.panel = None
        self.view = MusicView(self)
        self.added = asyncio.Event()
        self.task = None
        self.prefetch_task = None
        self.alone_task = None

    @property
    def voice(self):
        return self.guild.voice_client

    def add(self, track):
        self.queue.append(track)
        self.added.set()

    def toggle_pause(self):
        if self.voice.is_paused():
            self.voice.resume()
            if self.ends_at and self.paused_at:
                self.ends_at += time.time() - self.paused_at
            self.paused_at = None
        else:
            self.voice.pause()
            self.paused_at = time.time()

    def queue_text(self):
        """The first songs of the queue, as many as fit in a field."""
        lines = [f"`{i}` {track.link}  ·  {track.length}" for i, track in enumerate(self.queue[:5], start=1)]
        while True:
            hidden = len(self.queue) - len(lines)
            text = "\n".join(lines + ([f"...and {hidden} more"] if hidden else []))
            if len(text) <= 1024:
                return text
            lines.pop()

    def build_embed(self):
        track = self.current
        if not track:
            return discord.Embed(
                title="🎵 Nothing is playing",
                description="Add a song with `/play`.",
                color=discord.Color.greyple()
            )

        paused = bool(self.voice and self.voice.is_paused())
        embed = discord.Embed(
            title="⏸️ Paused" if paused else "🎶 Now playing",
            description=f"**{track.link}**",
            color=discord.Color.orange() if paused else discord.Color.green()
        )
        ends = f"\nEnds <t:{int(self.ends_at)}:R>" if self.ends_at and not paused else ""
        add_stats(embed, {
            "By": discord.utils.escape_markdown(track.uploader),
            "Length": track.length + ends,
            "Loop": "🔁 On" if self.loop else "Off",
        })
        if self.queue:
            name = f"📜 Up next  ·  {len(self.queue)} {'song' if len(self.queue) == 1 else 'songs'}"
            if all(song.duration and not song.live for song in self.queue):
                name += f"  ·  {format_length(sum(song.duration for song in self.queue))}"
            embed.add_field(name=name, value=self.queue_text(), inline=False)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        embed.set_footer(
            text=f"Requested by {track.requester.display_name}", icon_url=track.requester.display_avatar.url
        )
        return embed

    async def send_panel(self):
        """Move the panel to the bottom of the chat."""
        old, self.panel = self.panel, None
        self.view.update_buttons()
        if old:
            await quietly(old.delete())
        try:
            self.panel = await self.text_channel.send(embed=self.build_embed(), view=self.view)
        except discord.HTTPException as e:
            print(f"Could not send the music panel: {e}")

    async def refresh_panel(self):
        self.view.update_buttons()
        if self.panel:  # If it was deleted, the next song posts a new one
            await quietly(self.panel.edit(embed=self.build_embed(), view=self.view))

    async def report(self, text):
        try:
            await self.text_channel.send(embed=error_embed(text))
        except discord.HTTPException as e:
            print(f"Could not send a music message: {e}")

    async def prefetch(self):
        """Download the next song early to avoid gaps."""
        if self.queue and not self.queue[0].live:
            try:
                await get_song_file(self.queue[0])
            except ValueError:
                pass  # Reported when its turn comes

    def has_listeners(self):
        """Whether anyone can hear the music."""
        return any(can_hear(member) for member in self.voice.channel.members)

    async def open_source(self):
        """Prepare the current song's audio."""
        track = self.current
        # For converted songs: the channel's bitrate, within 128-256 kbps
        bitrate = min(max(self.voice.channel.bitrate // 1000, 128), 256)
        if not track.live:
            path = await get_song_file(track)
            codec, _ = await discord.FFmpegOpusAudio.probe(path)
            # Opus needs no conversion, so no quality is lost
            return discord.FFmpegOpusAudio(
                path, codec="copy" if codec == "opus" else None, bitrate=bitrate, options="-vn"
            )

        # Livestreams can't be downloaded
        if time.monotonic() - track.fetched > STREAM_MAX_AGE:
            track = self.current = await fetch_track(track.url, track.requester)
        return discord.FFmpegOpusAudio(
            track.info["url"],
            bitrate=bitrate,
            before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
            options="-vn"
        )

    async def play_once(self):
        """Play the current song to its end."""
        self.skipped = False
        source = await self.open_source()
        if self.skipped:  # Skipped while loading
            source.cleanup()
            return
        if not await asyncio.to_thread(has_audio, source):  # Check for sound first
            source.cleanup()
            raise ValueError(f"I couldn't play **{self.current.link}**, so I skipped it.")

        finished = asyncio.Event()
        event_loop = asyncio.get_running_loop()

        def after(error):  # Runs in the audio thread
            if error:
                print(f"Playback error: {error}")
            event_loop.call_soon_threadsafe(finished.set)

        self.voice.play(source, after=after)
        track = self.current
        self.ends_at = time.time() + track.duration if track.duration and not track.live else None
        self.paused_at = None
        self.prefetch_task = asyncio.create_task(self.prefetch())
        await self.send_panel()
        await finished.wait()

    async def run(self):
        reason = "Something went wrong, so I stopped the music."
        try:
            while True:
                if not self.queue:
                    self.current = self.ends_at = None
                    self.added.clear()
                    await self.refresh_panel()
                    try:
                        await asyncio.wait_for(self.added.wait(), timeout=MUSIC_IDLE)
                    except asyncio.TimeoutError:
                        reason = "The queue is empty, so I left. Use `/play` to start again."
                        break

                self.current = self.queue.pop(0)
                self.ends_at = None  # Known once it starts
                while True:
                    try:
                        await self.play_once()
                    except ValueError as e:
                        await self.report(str(e))
                        break
                    if self.skipped or not self.loop:
                        break
        except Exception:
            traceback.print_exc()
        await self.close(reason)

    async def close(self, reason):
        if self.closed:
            return
        self.closed = True
        if music_players.get(self.guild.id) is self:
            del music_players[self.guild.id]
        self.queue.clear()
        self.view.stop()
        if self.task and self.task is not asyncio.current_task():
            self.task.cancel()
        if self.voice:
            await self.voice.disconnect(force=True)

        embed = discord.Embed(title="👋 Music stopped", description=reason, color=discord.Color.greyple())
        if self.panel:
            await quietly(self.panel.edit(embed=embed, view=None))


class ListenerView(BaseView):
    """Buttons that only work for people listening."""

    async def interaction_check(self, interaction):
        problem = listening_problem(interaction)
        if problem:
            await send_error(interaction, problem)
        return not problem


class MusicView(ListenerView):
    """Player buttons."""

    def __init__(self, player):
        super().__init__(timeout=None)
        self.player = player

    def update_buttons(self):
        paused = bool(self.player.voice and self.player.voice.is_paused())
        self.pause_button.label = "Resume" if paused else "Pause"
        self.pause_button.emoji = "▶️" if paused else "⏸️"
        self.pause_button.disabled = self.skip_button.disabled = self.player.current is None
        self.loop_button.style = discord.ButtonStyle.success if self.player.loop else discord.ButtonStyle.secondary
        self.shuffle_button.disabled = len(self.player.queue) < 2
        self.remove_button.disabled = not self.player.queue

    async def update(self, interaction):
        self.update_buttons()
        await interaction.response.edit_message(embed=self.player.build_embed(), view=self)

    @discord.ui.button(label="Pause", emoji="⏸️", style=discord.ButtonStyle.primary)
    async def pause_button(self, interaction, button):
        self.player.toggle_pause()
        await self.update(interaction)

    @discord.ui.button(label="Skip", emoji="⏭️", style=discord.ButtonStyle.secondary)
    async def skip_button(self, interaction, button):
        await interaction.response.defer()
        self.player.skipped = True
        self.player.voice.stop()  # run() then moves on

    @discord.ui.button(label="Loop", emoji="🔁", style=discord.ButtonStyle.secondary)
    async def loop_button(self, interaction, button):
        self.player.loop = not self.player.loop
        await self.update(interaction)

    @discord.ui.button(label="Shuffle", emoji="🔀", style=discord.ButtonStyle.secondary)
    async def shuffle_button(self, interaction, button):
        random.shuffle(self.player.queue)
        await self.update(interaction)

    @discord.ui.button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def stop_button(self, interaction, button):
        await interaction.response.defer()
        await self.player.close(f"Stopped by {interaction.user.mention}.")

    @discord.ui.button(label="Remove a song", emoji="🗑️", style=discord.ButtonStyle.secondary, row=1)
    async def remove_button(self, interaction, button):
        if not self.player.queue:
            raise ValueError("The queue is empty.")
        view = RemoveView(self.player)
        view.delete_menu = interaction.delete_original_response
        await interaction.response.send_message("🗑️ Which songs should I remove?", view=view, ephemeral=True)


class RemoveSelect(discord.ui.Select):
    """Up to 25 queued songs, which is Discord's limit for one menu."""

    def __init__(self, tracks, first):
        last = first + len(tracks) - 1
        super().__init__(
            placeholder=f"Songs {first}-{last}" if last > first else f"Song {first}",
            max_values=len(tracks),
            options=[
                discord.SelectOption(
                    label=f"{i}. {track.title}"[:100], value=track.queue_id,
                    description=f"{track.length}  ·  Added by {track.requester.display_name}"[:100]
                )
                for i, track in enumerate(tracks, start=first)
            ]
        )

    async def callback(self, interaction):
        await self.view.remove(interaction, self.values)


class RemoveView(ListenerView):
    """Private menu to remove songs from the queue."""

    def __init__(self, player):
        super().__init__(timeout=REMOVE_TIMEOUT)
        self.player = player
        self.delete_menu = None  # Set before sending; deletes the message
        for start in range(0, len(player.queue), 25):
            self.add_item(RemoveSelect(player.queue[start:start + 25], start + 1))

    async def on_timeout(self):
        await quietly(self.delete_menu())

    async def remove(self, interaction, queue_ids):
        # The queue may have changed since the menu opened, so match by ID
        removed = [track for track in self.player.queue if track.queue_id in queue_ids]
        self.player.queue[:] = [track for track in self.player.queue if track.queue_id not in queue_ids]
        self.stop()
        if not removed:
            text = "That's no longer in the queue."
        elif len(removed) == 1:
            text = f"🗑️ Removed **{removed[0].link}**."
        else:
            text = f"🗑️ Removed {len(removed)} songs."
        await interaction.response.edit_message(
            content=None, embed=discord.Embed(description=text, color=discord.Color.greyple()), view=None
        )
        if removed:
            await self.player.refresh_panel()


def listening_problem(interaction):
    """Why this user can't control the music, or None."""
    voice = interaction.guild.voice_client
    if not interaction.user.voice or not interaction.user.voice.channel:
        return "Join a voice channel first."
    if voice and voice.channel != interaction.user.voice.channel:
        return f"I'm playing in {voice.channel.mention}. Join me there!"
    return None


def check_music_channel(guild, kicked=False):
    """Start or cancel the countdown to leave when nobody is listening."""
    player = music_players.get(guild.id)
    if not player or player.closed:
        return
    if player.voice and not kicked and player.has_listeners():
        if player.alone_task:
            player.alone_task.cancel()
            player.alone_task = None
    elif not player.alone_task:
        player.alone_task = asyncio.create_task(leave_if_alone(player, 5 if kicked or not player.voice else MUSIC_ALONE))


async def leave_if_alone(player, delay):
    await asyncio.sleep(delay)  # Someone may come back
    player.alone_task = None
    if not player.voice:
        await player.close("I was disconnected from the voice channel.")
    elif not player.has_listeners():
        await player.close("Nobody was listening, so I stopped the music.")


@bot.tree.command(name="play", description="Play a song in your voice channel 🎶")
@app_commands.describe(song="A song name, or a YouTube or SoundCloud link")
@app_commands.guild_only()
async def play(interaction: discord.Interaction, song: app_commands.Range[str, 1, 300]):
    missing = missing_music_parts()
    if missing:
        await send_error(interaction, f"Music isn't set up yet. The bot owner needs to install: {', '.join(missing)}.")
        return
    problem = listening_problem(interaction)
    if problem:
        await send_error(interaction, problem)
        return

    guild = interaction.guild
    channel = interaction.user.voice.channel
    if isinstance(channel, discord.StageChannel):
        await send_error(interaction, "I can't play in stage channels. Please use a normal voice channel.")
        return
    permissions = channel.permissions_for(guild.me)
    if not permissions.connect or not permissions.speak:
        await send_error(interaction, f"I need the Connect and Speak permissions in {channel.mention}.")
        return

    await interaction.response.defer()
    try:
        track = await fetch_track(song, interaction.user)
        async with music_lock:
            player = music_players.get(guild.id)
            if player and player.voice and player.voice.channel != channel:  # Joined elsewhere while loading
                raise ValueError(f"I'm playing in {player.voice.channel.mention}. Join me there!")
            if player and len(player.queue) >= MAX_QUEUE:
                raise ValueError(f"The queue is full ({MAX_QUEUE} songs).")
            if not player:
                if guild.voice_client:  # Left over from a failed session
                    await guild.voice_client.disconnect(force=True)
                await channel.connect(timeout=20, self_deaf=True)
                player = music_players[guild.id] = MusicPlayer(guild, interaction.channel)
                player.task = asyncio.create_task(player.run())
                check_music_channel(guild)  # They may have left already
            position = len(player.queue) + 1 if player.current or player.queue else 0
            player.add(track)
    except ValueError as e:
        await interaction.followup.send(embed=error_embed(str(e)))
        return
    except (discord.DiscordException, asyncio.TimeoutError, OSError, RuntimeError) as e:
        print(f"Could not join voice: {e!r}")
        await interaction.followup.send(embed=error_embed("I couldn't join your voice channel. Please try again."))
        return

    embed = user_embed(
        interaction.user, "➕ Added to the queue" if position else "🎵 Loading your song...",
        f"**{track.link}**", discord.Color.green()
    )
    add_stats(embed, {"Length": track.length, "Position": f"#{position} in the queue" if position else None})
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    await interaction.followup.send(embed=embed)
    if position:
        await player.refresh_panel()


@bot.tree.command(name="music", description="Show the music player and queue 🎵")
@app_commands.guild_only()
async def music(interaction: discord.Interaction):
    player = music_players.get(interaction.guild_id)
    if not player:
        await send_error(interaction, "Nothing is playing. Start with `/play`!")
        return
    await interaction.response.send_message("🎵 Here's the player:", ephemeral=True)
    player.text_channel = interaction.channel
    await player.send_panel()
