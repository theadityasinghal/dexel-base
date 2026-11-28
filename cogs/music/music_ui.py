import asyncio
import io
import logging
import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

import discord
from discord.ext import commands
import wavelink

from utils.image_generator import ImageGenerator, LeaderboardEntry
from utils.permissions import check as perm_check
from utils.icons import THUMBS, icon
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    confirm_in_place,
    create_v2_card_view,
    empty_hint,
    format_card_header,
    icon_button,
    module_header,
)
from utils.members import resolve_member

logger = logging.getLogger("dexel.music.ui")

MODULE = "music"


def _player_channel(player: Any) -> Any:
    return getattr(player, "channel", None) or getattr(player, "voice_channel", None)


def _active_listeners(player: Any) -> int:
    """Human, non-deafened listeners in the bot's voice channel (at least 1)."""
    ch = _player_channel(player)
    if not ch:
        return 1
    listeners = [m for m in ch.members if not m.bot and (not m.voice or (not m.voice.deaf and not m.voice.self_deaf))]
    return len(listeners) if listeners else 1


def _queue_owner_id(player: Any, user_id: int) -> Optional[int]:
    """The member counts as the queue's requester only if they requested every queued track."""
    queue = list(getattr(player, "queue", []) or [])
    if queue and all(Track.from_playable(t).requester_id == user_id for t in queue):
        return user_id
    return None


def sanitize_title(text: Optional[str], guild_id: Optional[int] = None) -> str:
    """Sanitizes track titles and artist names to prevent markdown syntax breakage, empty labels, and slurs."""
    if not text:
        return "Unknown Track"
    cleaned = str(text).replace("[", "(").replace("]", ")").replace("`", "'").replace("*", "").replace("_", " ")
    cleaned = " ".join(cleaned.split())
    if guild_id:
        try:
            from utils.censor import get_cached_censor_mode, censor_text
            mode = get_cached_censor_mode(guild_id)
            if mode != "off":
                cleaned = censor_text(cleaned, mode=mode)
        except Exception:
            pass
    return cleaned[:100] or "Unknown Track"


# preset key -> booth label. "reset" is the plain sound.
FILTER_PRESET_NAMES = {
    "reset": "Normal",
    "bass_low": "Bass Boost (Low)",
    "bass_high": "Bass Boost (High)",
    "nightcore": "Nightcore",
    "vaporwave": "Vaporwave",
    "8d": "8D Audio",
    "karaoke": "Karaoke",
    "tremolo": "Tremolo",
    "vibrato": "Vibrato",
}


def filters_for_preset(preset: str) -> "tuple[wavelink.Filters, str]":
    """Audio filters for a booth preset key, plus its label. Unknown keys give the plain sound."""
    filters = wavelink.Filters()
    filters.reset()
    if preset == "bass_low":
        filters.equalizer.set(bands=[
            {"band": 0, "gain": 0.20},
            {"band": 1, "gain": 0.15},
            {"band": 2, "gain": 0.10},
            {"band": 3, "gain": 0.05},
        ])
    elif preset == "bass_high":
        filters.equalizer.set(bands=[
            {"band": 0, "gain": 0.40},
            {"band": 1, "gain": 0.30},
            {"band": 2, "gain": 0.20},
            {"band": 3, "gain": 0.15},
            {"band": 4, "gain": 0.10},
        ])
    elif preset == "nightcore":
        filters.timescale.set(speed=1.3, pitch=1.3, rate=1.0)
    elif preset == "vaporwave":
        filters.timescale.set(speed=0.85, pitch=0.8, rate=1.0)
    elif preset == "8d":
        filters.rotation.set(rotation_hz=0.2)
    elif preset == "karaoke":
        filters.karaoke.set(level=1.0, mono_level=1.0, filter_band=220.0, filter_width=100.0)
    elif preset == "tremolo":
        filters.tremolo.set(frequency=4.0, depth=0.75)
    elif preset == "vibrato":
        filters.vibrato.set(frequency=6.0, depth=0.75)
    return filters, FILTER_PRESET_NAMES.get(preset, "Normal")


@dataclass
class Track:
    """Represents a playable audio track in Dexel's music engine."""
    title: str
    author: str
    duration: int  # In seconds
    uri: str
    stream_url: str = ""
    artwork: Optional[str] = None
    requester_id: int = 0
    requester_name: str = "Unknown"
    source: str = "JioSaavn"
    is_stream: bool = False
    raw_playable: Optional[Any] = None

    @classmethod
    def from_playable(cls, p: Any, requester_id: int = 0, requester_name: str = "Unknown", guild_id: Optional[int] = None) -> "Track":
        if isinstance(p, Track):
            return p
        extras = getattr(p, "extras", None)
        req_id = requester_id
        req_name = requester_name
        if isinstance(extras, dict):
            req_id = extras.get("requester_id", req_id)
            req_name = extras.get("requester_name", req_name)
        elif extras is not None:
            req_id = getattr(extras, "requester_id", req_id)
            req_name = getattr(extras, "requester_name", req_name)
        source = getattr(p, "source", "jiosaavn")
        if isinstance(source, str):
            source = {"jiosaavn": "JioSaavn", "http": "Direct link"}.get(source.lower(), source.title())
        length_ms = getattr(p, "length", 0) or 0
        is_stream = bool(getattr(p, "is_stream", False) or (length_ms <= 0))
        raw_title = getattr(p, "title", "Unknown Track") or "Unknown Track"
        raw_author = getattr(p, "author", "Unknown Artist") or "Unknown Artist"
        return cls(
            title=sanitize_title(str(raw_title), guild_id=guild_id),
            author=sanitize_title(str(raw_author), guild_id=guild_id),
            duration=int(length_ms // 1000),
            uri=getattr(p, "uri", ""),
            stream_url="",
            artwork=getattr(p, "artwork", None),
            requester_id=req_id,
            requester_name=sanitize_title(str(req_name), guild_id=guild_id),
            source=source,
            is_stream=is_stream,
            raw_playable=p,
        )


def format_duration(seconds: int, is_stream: bool = False) -> str:
    """Format seconds into MM:SS or HH:MM:SS, or LIVE for streams."""
    if is_stream:
        return "LIVE"
    if not seconds or seconds <= 0:
        return "0:00"
    secs = int(seconds)
    hours = secs // 3600
    minutes = (secs % 3600) // 60
    rem_secs = secs % 60
    if hours > 0:
        return f"{hours}:{minutes:02d}:{rem_secs:02d}"
    return f"{minutes}:{rem_secs:02d}"


def album_name(playable: Any) -> str:
    """Album name of a wavelink track, or '' when unknown."""
    album = getattr(playable, "album", None)
    name = getattr(album, "name", None) if album else None
    return sanitize_title(str(name)) if name else ""


def lyrics_block(player: Any, guild_id: Optional[int] = None) -> str:
    """Three lyric lines around the playback position: previous (small), current (bold), next (small)."""
    from utils import lyrics as lyr

    found = getattr(player, "lyrics", None)
    if getattr(player, "lyrics_loading", False):
        return "-# Loading lyrics..."
    if not found:
        return "-# No lyrics for this song"
    if not found.synced:
        return "-# Only untimed lyrics for this song"
    pos = float(getattr(player, "position", 0) or 0) / 1000.0 + lyr.LEAD
    earlier, current, upcoming = lyr.window(found.lines, pos, before=1, after=1)

    def clean(text: Optional[str]) -> str:
        if not text or text == lyr.GAP:
            return "♪"
        text = discord.utils.escape_markdown(text.strip())[:200]
        if guild_id:
            try:
                from utils.censor import get_cached_censor_mode, censor_text
                mode = get_cached_censor_mode(guild_id)
                if mode != "off":
                    text = censor_text(text, mode=mode)
            except Exception:
                pass
        return text

    prev_line = clean(earlier[-1]) if earlier else "\u200b"
    next_line = clean(upcoming[0]) if upcoming else "\u200b"
    return f"-# {prev_line}\n**{clean(current)}**\n-# {next_line}"


LOOP_MODES = ("off", "queue", "song")
LOOP_LABELS = {"off": "Off", "queue": "Queue", "song": "Song"}


def loop_label(player: Any) -> str:
    """'Off', 'Queue' or 'Song'."""
    return LOOP_LABELS.get(getattr(player, "loop_mode", "off"), "Off")


def next_loop_mode(mode: str) -> str:
    """Loop button cycle: Off -> Queue -> Song -> Off."""
    return LOOP_MODES[(LOOP_MODES.index(mode) + 1) % len(LOOP_MODES)] if mode in LOOP_MODES else "queue"


def format_time_left(seconds: int) -> str:
    """Short remaining time: '52m', '3h 10m'."""
    minutes = max(1, int(seconds) // 60) if seconds > 0 else 0
    if minutes < 60:
        return f"{minutes}m"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h {mins}m" if mins else f"{hours}h"


def create_progress_bar(position_sec: int, duration_sec: int, bar_length: int = 12) -> str:
    """Creates a sleek text progress bar with current and total timestamps."""
    if duration_sec <= 0:
        return "`LIVE`"
    progress = max(0.0, min(1.0, position_sec / duration_sec))
    filled_length = int(round(bar_length * progress))
    filled_length = max(0, min(bar_length, filled_length))
    bar = "━" * filled_length + "●" + "─" * (bar_length - filled_length)
    return f"`{format_duration(position_sec)}` {bar} `{format_duration(duration_sec)}`"


# =====================================================================
# 1. MUSIC BOOTH VIEW (Components V2 — Clean, No Accent Color, No Emojis)
# =====================================================================

LIKED_LIMIT = 1000


def build_info_embed(player: Any, guild_id: int, skip_votes: Optional[Set[int]] = None) -> discord.Embed:
    """Session details for the booth's Info button, as a 3-column embed."""
    track = Track.from_playable(player.current, guild_id=guild_id)
    queue = list(getattr(player, "queue", []) or [])
    queue_secs = sum(int((getattr(t, "length", 0) or 0) // 1000) for t in queue)
    pos = player.get_position() if hasattr(player, "get_position") else 0
    listeners = _active_listeners(player)
    required = max(1, math.ceil(listeners * 0.5))
    found = getattr(player, "lyrics", None)

    emb = discord.Embed(title=track.title[:256], url=track.uri or None, description=track.author[:4096], color=COLOR_DEFAULT)
    if track.artwork:
        emb.set_thumbnail(url=track.artwork)
    autoplay = f"On, {format_time_left(player.autoplay_left())} left" if getattr(player, "autoplay_on", False) else "Off"
    if autoplay != "Off" and getattr(player, "loop_mode", "off") != "off":
        autoplay += " (waits while Loop is on)"
    if getattr(player, "lyrics_on", False):
        lyrics_state = f"On, {found.source}" if found else "On, none found"
    else:
        lyrics_state = "Off"
    ch = _player_channel(player)
    fields = [
        ("Requested by", track.requester_name),
        ("Position", f"{format_duration(pos)} / {format_duration(track.duration, track.is_stream)}"),
        ("Volume", f"{int(getattr(player, 'volume', 100) or 100)}%"),
        ("Loop", loop_label(player)),
        ("Effect", getattr(player, "active_filter_name", "Normal")),
        ("Autoplay", autoplay),
        ("Queue", f"{len(queue)} songs, {format_duration(queue_secs)}" if queue else "Empty"),
        ("Skip votes", f"{len(skip_votes or ())}/{required}"),
        ("Voice channel", f"<#{ch.id}>" if ch else "None"),
        ("Album", album_name(player.current) or "Unknown"),
        ("Source", f"[{track.source}]({track.uri})" if track.uri else track.source),
        ("Lyrics", lyrics_state),
    ]
    for name, value in fields:
        emb.add_field(name=name, value=str(value)[:1024] or "None", inline=True)
    return emb


class VolumeModal(discord.ui.Modal, title="Set Volume"):
    """Quick modal for setting an exact music playback volume."""

    def __init__(self, bot: commands.Bot, guild_id: int, player: Optional[Any], current_vol: int):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.player = player
        self.vol_input = discord.ui.TextInput(
            label="Volume Level (1-200%)",
            placeholder="Enter volume percentage, e.g. 80",
            default=str(current_vol),
            min_length=1,
            max_length=3,
        )
        self.add_item(self.vol_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        val_str = self.vol_input.value.strip()
        try:
            val = int(val_str)
            val = max(1, min(200, val))
        except ValueError:
            await interaction.response.send_message("Please enter a valid number between 1 and 200.", ephemeral=True)
            return

        if self.player:
            await self.player.set_volume(val)

        cog = self.bot.get_cog("Music")
        if cog:
            await cog.update_config(self.guild_id, volume=val)
            if hasattr(cog, "_update_music_booth"):
                await cog._update_music_booth(self.guild_id)

        await interaction.response.defer()


class MusicBoothView(ModernV2LayoutView):
    """
    Minimalist Components V2 Music Booth Control Center.
    Controls: Prev, Play/Pause, Skip, Loop, Queue, Vol -, Vol +, Volume, Effects.
    """

    def __init__(
        self,
        bot: commands.Bot,
        guild_id: int,
        player: Optional[Any] = None,
        config_data: Optional[Dict[str, Any]] = None,
        skip_votes: Optional[Set[int]] = None,
        transition_state: Optional[str] = None,
    ):
        super().__init__(timeout=None)  # Persistent booth
        self.bot = bot
        self.guild_id = guild_id
        self.player = player
        self.config_data = config_data or {}
        if skip_votes is None:
            cog = bot.get_cog("Music")
            skip_votes = cog.votes(guild_id) if cog and hasattr(cog, "votes") else set()
        self.skip_votes = skip_votes
        self.transition_state = transition_state
        self.build_components()

    def update_state(
        self,
        player: Optional[Any] = None,
        config_data: Optional[Dict[str, Any]] = None,
        skip_votes: Optional[Set[int]] = None,
        transition_state: Optional[str] = None,
    ) -> None:
        """Update live internal state and rebuild components."""
        if player is not None:
            self.player = player
        if config_data is not None:
            self.config_data = config_data
        if skip_votes is not None:
            self.skip_votes = skip_votes
        self.transition_state = transition_state
        self.build_components()

    def _button(self, name: str, callback: Any, *, style: discord.ButtonStyle = discord.ButtonStyle.secondary,
                disabled: bool = False, label: Optional[str] = None) -> discord.ui.Button:
        btn = discord.ui.Button(
            emoji=icon(name),
            label=label,
            style=style,
            disabled=disabled,
            custom_id=f"music_{name}_{self.guild_id}",
        )
        btn.callback = callback
        return btn

    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container()
        on = discord.ButtonStyle.success
        off = discord.ButtonStyle.secondary

        # Transition shade state
        if self.transition_state:
            container.add_item(discord.ui.TextDisplay(f"{format_card_header('Music Booth')}\n-# {self.transition_state}"))
            self.add_item(container)
            return

        player = self.player
        has_player = bool(player and player.current)
        is_connected = bool(player and getattr(player, "connected", False))
        is_paused = bool(has_player and (getattr(player, "paused", False) or getattr(player, "is_paused", False)))

        if has_player:
            track: Track = Track.from_playable(player.current, guild_id=self.guild_id)
            love = self._button("love", self._on_love, style=discord.ButtonStyle.danger)
            container.add_item(discord.ui.Section(discord.ui.TextDisplay(format_card_header(track.title)), accessory=love))

            album = album_name(player.current)
            sub = f"{track.author} · {album}" if album else track.author
            queue = list(getattr(player, "queue", []) or [])
            if queue:
                nxt = Track.from_playable(queue[0], guild_id=self.guild_id)
                more = f" (+{len(queue) - 1} more)" if len(queue) > 1 else ""
                sub += f"\n-# Up next: {nxt.title}{more}"
            if track.artwork:
                container.add_item(discord.ui.Section(discord.ui.TextDisplay(sub), accessory=discord.ui.Thumbnail(track.artwork)))
            else:
                container.add_item(discord.ui.TextDisplay(sub))

            if getattr(player, "lyrics_on", False):
                container.add_item(discord.ui.Separator(visible=True))
                container.add_item(discord.ui.TextDisplay(lyrics_block(player, self.guild_id)))

            container.add_item(discord.ui.Separator(visible=True))
            pos = player.get_position() if hasattr(player, "get_position") else int((getattr(player, "position", 0) or 0) // 1000)
            bar = create_progress_bar(pos, track.duration)
            container.add_item(discord.ui.TextDisplay(f"{bar}\n-# Paused" if is_paused else bar))
        else:
            idle = f"{format_card_header('Music Booth')}\nPlay a song with `/play` to start."
            container.add_item(discord.ui.Section(discord.ui.TextDisplay(idle), accessory=discord.ui.Thumbnail(THUMBS["music"])))

        container.add_item(discord.ui.Separator(visible=True))

        has_history = bool(player and len(getattr(player, "history", [])) > 0)
        autoplay_on = bool(getattr(player, "autoplay_on", False)) if player else False
        loop_mode = getattr(player, "loop_mode", "off") if has_player else "off"
        lyrics_on = bool(getattr(player, "lyrics_on", False)) if player else False
        fx_on = bool(has_player and getattr(player, "active_filter_name", "Normal") != "Normal")

        vote_label = None
        if has_player and self.skip_votes:
            required = max(1, math.ceil(self._get_active_listeners_count() * 0.5))
            vote_label = f"{len(self.skip_votes)}/{required}"

        row1 = discord.ui.ActionRow()
        row1.add_item(self._button("autoplay", self._on_autoplay, style=on if autoplay_on else off, disabled=not is_connected))
        row1.add_item(self._button("back", self._on_prev, disabled=not (has_player and has_history)))
        row1.add_item(self._button("play" if is_paused else "pause", self._on_play_pause, style=discord.ButtonStyle.primary, disabled=not has_player))
        row1.add_item(self._button("next", self._on_skip, disabled=not has_player, label=vote_label))
        loop_btn = self._button("loop1" if loop_mode == "song" else "loop", self._on_loop,
                                style=on if loop_mode != "off" else off, disabled=not has_player)
        loop_btn.custom_id = f"music_loop_{self.guild_id}"
        row1.add_item(loop_btn)

        row2 = discord.ui.ActionRow()
        row2.add_item(self._button("volume", self._on_vol_modal, disabled=not has_player))
        row2.add_item(self._button("volup", self._on_vol_up, disabled=not has_player))
        row2.add_item(self._button("voldown", self._on_vol_down, disabled=not has_player))
        row2.add_item(self._button("listplus", self._on_add_to_playlist, disabled=not has_player))

        row3 = discord.ui.ActionRow()
        row3.add_item(self._button("effects", self._on_effects_button, style=on if fx_on else off, disabled=not has_player))
        row3.add_item(self._button("queue", self._on_queue_button))
        row3.add_item(self._button("lyrics", self._on_lyrics, style=on if lyrics_on else off, disabled=not is_connected))
        row3.add_item(self._button("info", self._on_info, disabled=not has_player))

        container.add_item(row1)
        container.add_item(row2)
        container.add_item(row3)
        self.add_item(container)

    def _get_active_listeners_count(self) -> int:
        """Counts human listeners in the bot's voice channel."""
        ch = getattr(self.player, "channel", None) or getattr(self.player, "voice_channel", None)
        if not ch:
            return 1
        listeners = [m for m in ch.members if not m.bot and (not m.voice or (not m.voice.deaf and not m.voice.self_deaf))]
        return len(listeners) if listeners else 1

    async def _verify_voice_membership(self, interaction: discord.Interaction) -> bool:
        """Ensures the interacting user is in the same voice channel as the bot."""
        if not interaction.user or not isinstance(interaction.user, discord.Member):
            return False

        if not interaction.user.voice or not interaction.user.voice.channel:
            err = create_v2_card_view(
                title="Voice Channel Required",
                description="Join a voice channel to use Music Booth controls.",
            )
            await interaction.response.send_message(view=err, ephemeral=True)
            return False

        ch = getattr(self.player, "channel", None) or getattr(self.player, "voice_channel", None)
        if ch and interaction.user.voice.channel.id != ch.id:
            err = create_v2_card_view(
                title="Wrong Voice Channel",
                description=f"Join <#{ch.id}> to control playback.",
            )
            await interaction.response.send_message(view=err, ephemeral=True)
            return False

        return True

    # --- Callbacks ---

    async def _on_play_pause(self, interaction: discord.Interaction) -> None:
        if not await self._verify_voice_membership(interaction):
            return

        await interaction.response.defer()

        if not self.player or not self.player.current:
            return

        is_currently_paused = getattr(self.player, "paused", False) or getattr(self.player, "is_paused", False)
        
        # Trigger 1.5s transitional shade state
        shade_label = "Resuming playback..." if is_currently_paused else "Pausing playback..."
        self.update_state(transition_state=shade_label)
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            if interaction.message:
                try:
                    await interaction.message.edit(view=self)
                except Exception:
                    pass

        if is_currently_paused:
            await self.player.pause(False)
        else:
            await self.player.pause(True)

        cog = self.bot.get_cog("Music")
        if cog and hasattr(cog, "_refresh_voice_status"):
            self.bot.loop.create_task(cog._refresh_voice_status(self.player))
        if cog and hasattr(cog, "_schedule_shade_transition"):
            self.bot.loop.create_task(cog._schedule_shade_transition(self.guild_id, 1.5))
        else:
            self.update_state(transition_state=None)
            try:
                await interaction.edit_original_response(view=self)
            except Exception:
                if interaction.message:
                    try:
                        await interaction.message.edit(view=self)
                    except Exception:
                        pass

    async def _on_skip(self, interaction: discord.Interaction) -> None:
        if not await self._verify_voice_membership(interaction):
            return

        cog = self.bot.get_cog("Music")
        if not self.player or not self.player.current or not cog or not isinstance(interaction.user, discord.Member):
            await interaction.response.defer()
            return

        await interaction.response.defer()
        status, count, required = await cog.request_skip(interaction.user, refresh_booth=False)

        if status == "skipped":
            self.update_state(transition_state="Skipping track...")
        elif status in ("voted", "already"):
            self.build_components()
        else:
            return
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            if interaction.message:
                try:
                    await interaction.message.edit(view=self)
                except Exception:
                    pass

        if status == "voted":
            card = create_v2_card_view(
                title="Skip Vote Registered",
                description=f"**{interaction.user.display_name}** voted to skip ({count}/{required}).",
            )
            await interaction.followup.send(view=card, ephemeral=True)
        elif status == "already":
            card = create_v2_card_view(
                title="Already Voted",
                description=f"Skip vote recorded ({count}/{required} votes needed).",
            )
            await interaction.followup.send(view=card, ephemeral=True)

    async def _on_autoplay(self, interaction: discord.Interaction) -> None:
        """Turns session autoplay on or off (runs for hyperparams.MUSIC_AUTOPLAY_SECONDS)."""
        if not await self._verify_voice_membership(interaction):
            return
        await interaction.response.defer()
        cog = self.bot.get_cog("Music")
        if not self.player or not cog or not hasattr(cog, "toggle_autoplay"):
            return
        await cog.toggle_autoplay(self.player)
        self.build_components()
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            if interaction.message:
                try:
                    await interaction.message.edit(view=self)
                except Exception:
                    pass

    async def _on_lyrics(self, interaction: discord.Interaction) -> None:
        """Shows or hides live lyrics on the booth for this session."""
        if not await self._verify_voice_membership(interaction):
            return
        await interaction.response.defer()
        cog = self.bot.get_cog("Music")
        if not self.player or not cog or not hasattr(cog, "toggle_lyrics"):
            return
        await cog.toggle_lyrics(self.player)

    async def _on_love(self, interaction: discord.Interaction) -> None:
        """Adds the current song to (or removes it from) the clicker's liked songs."""
        cog = self.bot.get_cog("Music")
        if not self.player or not self.player.current or not cog:
            await interaction.response.defer()
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await cog.toggle_like(interaction.user.id, self.player.current)
        title = Track.from_playable(self.player.current, guild_id=self.guild_id).title
        if result is None:
            card = create_v2_card_view(title="Liked Songs Unavailable", description="Liked songs can't be saved right now. Try again later.")
        else:
            liked, count = result
            if liked is None:
                card = create_v2_card_view(title="Liked Songs Full", description=f"You have {count} liked songs, the most allowed. Remove some with `/music liked` first.")
            elif liked:
                card = create_v2_card_view(title="Liked", description=f"Added **{title}** to your liked songs ({count}/{LIKED_LIMIT}).")
            else:
                card = create_v2_card_view(title="Removed", description=f"Removed **{title}** from your liked songs.")
        await interaction.followup.send(view=card, ephemeral=True)

    async def _on_add_to_playlist(self, interaction: discord.Interaction) -> None:
        """Private picker to add the current song to one of the clicker's playlists."""
        if not self.player or not self.player.current:
            await interaction.response.defer()
            return
        from cogs.music.playlist_ui import AddToPlaylistView, track_row

        title = Track.from_playable(self.player.current, guild_id=self.guild_id).title
        view = AddToPlaylistView(self.bot, interaction.user.id, [track_row(self.player.current)], title, self.guild_id)
        await interaction.response.send_message(view=await view.refresh(), ephemeral=True)

    async def _on_info(self, interaction: discord.Interaction) -> None:
        """Private embed with the session's details."""
        if not self.player or not self.player.current:
            await interaction.response.defer()
            return
        await interaction.response.send_message(embed=build_info_embed(self.player, self.guild_id, self.skip_votes), ephemeral=True)

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        if not await self._verify_voice_membership(interaction):
            return

        await interaction.response.defer()

        cog = self.bot.get_cog("Music")
        if not self.player or not cog or len(getattr(self.player, "history", [])) == 0:
            return

        self.update_state(transition_state="Switching to previous track...")
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            if interaction.message:
                try:
                    await interaction.message.edit(view=self)
                except Exception:
                    pass

        await cog.go_back(self.player)
        if hasattr(cog, "_schedule_shade_transition"):
            self.bot.loop.create_task(cog._schedule_shade_transition(self.guild_id, 1.5))

    async def _on_loop(self, interaction: discord.Interaction) -> None:
        if not await self._verify_voice_membership(interaction):
            return

        await interaction.response.defer()

        if not self.player:
            return

        self.player.loop_mode = next_loop_mode(getattr(self.player, "loop_mode", "off"))
        self.build_components()
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            if interaction.message:
                try:
                    await interaction.message.edit(view=self)
                except Exception:
                    pass

    async def _on_queue_button(self, interaction: discord.Interaction) -> None:
        """Opens ephemeral queue browser."""
        queue_view = QueueView(self.bot, self.guild_id, self.player, opener_id=interaction.user.id)
        await interaction.response.send_message(view=queue_view, ephemeral=True)

    async def _on_vol_down(self, interaction: discord.Interaction) -> None:
        """Lowers volume by 10%."""
        if not await self._verify_voice_membership(interaction):
            return
        if not self.player:
            await interaction.response.defer()
            return
        curr_vol = int(getattr(self.player, "volume", 100) or 100)
        new_vol = max(1, curr_vol - 10)
        await self.player.set_volume(new_vol)
        cog = self.bot.get_cog("Music")
        if cog:
            await cog.update_config(self.guild_id, volume=new_vol)
        self.build_components()
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            pass

    async def _on_vol_up(self, interaction: discord.Interaction) -> None:
        """Increases volume by 10%."""
        if not await self._verify_voice_membership(interaction):
            return
        if not self.player:
            await interaction.response.defer()
            return
        curr_vol = int(getattr(self.player, "volume", 100) or 100)
        new_vol = min(200, curr_vol + 10)
        await self.player.set_volume(new_vol)
        cog = self.bot.get_cog("Music")
        if cog:
            await cog.update_config(self.guild_id, volume=new_vol)
        self.build_components()
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            pass

    async def _on_vol_modal(self, interaction: discord.Interaction) -> None:
        """Opens modal for precise volume configuration."""
        if not await self._verify_voice_membership(interaction):
            return
        curr_vol = int(getattr(self.player, "volume", 100) or 100) if self.player else 100
        modal = VolumeModal(self.bot, self.guild_id, self.player, curr_vol)
        await interaction.response.send_modal(modal)

    async def _on_effects_button(self, interaction: discord.Interaction) -> None:
        """Opens interactive audio controls/effects panel."""
        if not await self._verify_voice_membership(interaction):
            return
        controls_view = MusicAudioControlsView(self.bot, self.guild_id, self.player, opener_id=interaction.user.id)
        await interaction.response.send_message(view=controls_view, ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        """Gracefully handles Lavalink session desyncs and transient errors."""
        err = create_v2_card_view(
            title="Action Unavailable",
            description="The music session has updated. Please use `/play` to queue or resume tracks.",
        )
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(view=err, ephemeral=True)
            else:
                await interaction.followup.send(view=err, ephemeral=True)
        except Exception:
            pass


# Backward compatibility alias
DJBoothView = MusicBoothView


# =====================================================================
# 2. AUDIO CONTROLS & EFFECTS VIEW (Bass Boost, Nightcore, 8D, etc.)
# =====================================================================

class MusicAudioControlsView(ModernV2LayoutView):
    """
    Interactive Components V2 Audio FX Controller.
    Presets: Normal, Bass Boost (Low / High), Nightcore, Vaporwave, 8D Audio, Karaoke, Tremolo, Vibrato.
    """

    def __init__(
        self,
        bot: commands.Bot,
        guild_id: int,
        player: Optional[Any],
        opener_id: int,
    ):
        super().__init__(timeout=600.0)
        self.bot = bot
        self.guild_id = guild_id
        self.player = player
        self.opener_id = opener_id
        self.build_components()

    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container()  # No container accent color

        current_fx = getattr(self.player, "active_filter_name", "Normal") if self.player else "Normal"

        header_text = f"### Audio Controls & Effects\n*Active Preset: **{current_fx}***"
        container.add_item(discord.ui.TextDisplay(header_text))
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Select an audio effect preset to modify playback in real time."))

        # Dropdown for effect presets
        row_select = discord.ui.ActionRow()
        options = [
            discord.SelectOption(label="Normal (Reset Filters)", value="reset", description="Clear all audio filters and restore original sound"),
            discord.SelectOption(label="Bass Boost (Low)", value="bass_low", description="Subtle low-end equalizer boost"),
            discord.SelectOption(label="Bass Boost (High)", value="bass_high", description="Heavy low-end equalizer boost"),
            discord.SelectOption(label="Nightcore", value="nightcore", description="Faster speed & high-pitched vocal boost (1.3x)"),
            discord.SelectOption(label="Vaporwave", value="vaporwave", description="Slowed reverb & low-pitched vibe (0.85x)"),
            discord.SelectOption(label="8D Audio / Spatial", value="8d", description="Surround sound rotating audio experience"),
            discord.SelectOption(label="Karaoke", value="karaoke", description="Suppresses vocal frequencies"),
            discord.SelectOption(label="Tremolo", value="tremolo", description="Oscillating volume modulation effect"),
            discord.SelectOption(label="Vibrato", value="vibrato", description="Wobbly pitch pitch modulation effect"),
        ]

        # Mark default selection
        for opt in options:
            if opt.label.startswith(current_fx):
                opt.default = True

        fx_select = discord.ui.Select(
            placeholder="Choose Audio Effect...",
            options=options,
            min_values=1,
            max_values=1,
            custom_id="music_fx_select",
        )
        fx_select.callback = self._on_select_effect
        row_select.add_item(fx_select)
        container.add_item(row_select)

        self.add_item(container)

    async def _on_select_effect(self, interaction: discord.Interaction) -> None:
        if not self.player:
            await interaction.response.send_message("No active music player found.", ephemeral=True)
            return
        ch = _player_channel(self.player)
        voice = getattr(interaction.user, "voice", None)
        if not ch or not voice or not voice.channel or voice.channel.id != ch.id:
            where = f"<#{ch.id}>" if ch else "the bot's voice channel"
            await interaction.response.send_message(f"Join {where} to change audio effects.", ephemeral=True)
            return

        values = interaction.data.get("values", [])
        if not values:
            await interaction.response.defer()
            return

        preset = values[0]
        filters, name = filters_for_preset(preset)
        self.player.active_filter_name = name
        self.player.active_filter_key = preset if preset in FILTER_PRESET_NAMES else "reset"

        try:
            await self.player.set_filters(filters, seek=True)
        except Exception as e:
            logger.debug(f"[Music] Error setting audio filters: {e}")

        self.build_components()
        await interaction.response.edit_message(view=self)

        # Sync Music Booth
        cog = self.bot.get_cog("Music")
        if cog and hasattr(cog, "_update_music_booth"):
            self.bot.loop.create_task(cog._update_music_booth(self.guild_id))


# =====================================================================
# 3. QUEUE BROWSER VIEW (Paginated Components V2 — No Container Color)
# =====================================================================

class LikedSongsView(ModernV2LayoutView):
    """Private list of a member's liked songs: pages, Play all, Shuffle, and play or remove one."""

    PAGE = 10

    def __init__(self, bot: commands.Bot, user_id: int, guild_id: Optional[int]) -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.user_id = user_id
        self.guild_id = guild_id
        self.page = 0
        self.total = 0
        self.rows: List[Dict[str, Any]] = []

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    async def _db(self) -> Any:
        cog = self.bot.get_cog("Music")
        return await cog._get_db() if cog else None

    async def refresh(self) -> None:
        db = await self._db()
        self.total = await db.count_liked_songs(self.user_id) if db else 0
        pages = max(1, math.ceil(self.total / self.PAGE))
        self.page = max(0, min(self.page, pages - 1))
        self.rows = await db.get_liked_songs(self.user_id, self.page * self.PAGE, self.PAGE) if db and self.total else []
        self.build()

    def build(self) -> None:
        self.clear_items()
        container = discord.ui.Container()
        status = (
            f"**{self.total} of {LIKED_LIMIT} liked songs.** Pick one to play or remove it, or play them all."
            if self.total else
            "**No liked songs yet.**"
        )
        container.add_item(module_header("Liked Songs", "music", status))
        container.add_item(discord.ui.Separator(visible=True))

        if not self.rows:
            container.add_item(discord.ui.TextDisplay(empty_hint("Press the heart on the music booth to save a song here.")))
            self.add_item(container)
            return

        start = self.page * self.PAGE
        lines = []
        for i, r in enumerate(self.rows, start=start + 1):
            title = sanitize_title(r["title"], self.guild_id)
            author = sanitize_title(r["author"], self.guild_id)
            lines.append(f"`{i}.` [{title}]({r['uri']}) · {author} · {format_duration(int(r.get('duration_seconds') or 0))}")
        container.add_item(discord.ui.TextDisplay("\n".join(lines)[:3900]))
        container.add_item(discord.ui.Separator(visible=True))

        select = discord.ui.Select(placeholder="Pick a song to play or remove", min_values=1, max_values=1)
        for i, r in enumerate(self.rows):
            label = f"{sanitize_title(r['title'], self.guild_id)}"[:100]
            select.add_option(label=label, value=str(i), description=sanitize_title(r["author"], self.guild_id)[:100])
        select.callback = self._on_pick
        container.add_item(discord.ui.ActionRow(select))

        pages = max(1, math.ceil(self.total / self.PAGE))
        row = discord.ui.ActionRow()
        prev_btn = icon_button(None, "prev", discord.ButtonStyle.secondary, self._on_prev, disabled=self.page == 0)
        next_btn = icon_button(None, "forward", discord.ButtonStyle.secondary, self._on_next, disabled=self.page >= pages - 1)
        play_btn = icon_button("Play all", "play", discord.ButtonStyle.primary, self._on_play_all)
        shuffle_btn = icon_button("Shuffle", "shuffle", discord.ButtonStyle.secondary, self._on_shuffle)
        for b in (prev_btn, next_btn, play_btn, shuffle_btn):
            row.add_item(b)
        container.add_item(row)
        container.add_item(discord.ui.TextDisplay(f"-# Page {self.page + 1}/{pages}. Play all queues up to 100 songs."))
        self.add_item(container)

    async def _redraw(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.refresh()
        await interaction.edit_original_response(view=self)

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        self.page -= 1
        await self._redraw(interaction)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        self.page += 1
        await self._redraw(interaction)

    async def _all_rows(self) -> List[Dict[str, Any]]:
        db = await self._db()
        return await db.get_liked_songs(self.user_id, 0, 100) if db else []

    async def _play(self, interaction: discord.Interaction, rows: List[Dict[str, Any]]) -> None:
        cog = self.bot.get_cog("Music")
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not cog or not rows:
            return
        await cog.play_liked(interaction, rows)

    async def _on_play_all(self, interaction: discord.Interaction) -> None:
        await self._play(interaction, await self._all_rows())

    async def _on_shuffle(self, interaction: discord.Interaction) -> None:
        import random

        rows = await self._all_rows()
        random.shuffle(rows)
        await self._play(interaction, rows)

    async def _on_pick(self, interaction: discord.Interaction) -> None:
        values = interaction.data.get("values") or []
        if not values:
            await interaction.response.defer()
            return
        row = self.rows[int(values[0])]
        view = LikedSongActionView(self, row)
        title = sanitize_title(row["title"], self.guild_id)
        await interaction.response.send_message(view=view.build(title), ephemeral=True)


class LikedSongActionView(ModernV2LayoutView):
    """Play or remove one liked song."""

    def __init__(self, parent: "LikedSongsView", row: Dict[str, Any]) -> None:
        super().__init__(timeout=300)
        self.parent = parent
        self.row = row

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.parent.user_id

    def build(self, title: str) -> "LikedSongActionView":
        self.clear_items()
        container = discord.ui.Container()
        container.add_item(discord.ui.TextDisplay(f"{format_card_header(title)}\n{sanitize_title(self.row['author'])}"))
        row = discord.ui.ActionRow()
        play_btn = discord.ui.Button(emoji=icon("play"), label="Play", style=discord.ButtonStyle.primary)
        play_btn.callback = self._on_play
        remove_btn = discord.ui.Button(emoji=icon("trash"), label="Remove", style=discord.ButtonStyle.danger)
        remove_btn.callback = self._on_remove
        row.add_item(play_btn)
        row.add_item(remove_btn)
        container.add_item(row)
        self.add_item(container)
        return self

    async def _on_play(self, interaction: discord.Interaction) -> None:
        await self.parent._play(interaction, [self.row])

    async def _on_remove(self, interaction: discord.Interaction) -> None:
        db = await self.parent._db()
        removed = await db.remove_liked_song(self.parent.user_id, self.row["track_key"]) if db else False
        msg = "Removed from your liked songs." if removed else "It was already removed."
        await interaction.response.edit_message(view=create_v2_card_view(title="Removed" if removed else "Not Found", description=msg))


class QueueView(ModernV2LayoutView):
    """
    Paginated interactive Queue Browser.
    Features: Next/Prev page, Shuffle, Clear, and track removal dropdown.
    """

    ITEMS_PER_PAGE = 5

    def __init__(
        self,
        bot: commands.Bot,
        guild_id: int,
        player: Optional[Any],
        opener_id: int,
        page: int = 0,
    ):
        super().__init__(timeout=600.0)
        self.bot = bot
        self.guild_id = guild_id
        self.player = player
        self.opener_id = opener_id
        self.page = page
        self.build_components()

    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container()  # No container accent color

        tracks = [Track.from_playable(t, guild_id=self.guild_id) for t in self.player.queue] if (self.player and hasattr(self.player, "queue")) else []
        total_tracks = len(tracks)
        max_pages = max(1, math.ceil(total_tracks / self.ITEMS_PER_PAGE))
        self.page = max(0, min(self.page, max_pages - 1))

        total_duration_sec = sum(t.duration for t in tracks if t.duration > 0)
        if self.player and self.player.current:
            curr_item: Track = Track.from_playable(self.player.current, guild_id=self.guild_id)
            if curr_item.duration > 0:
                pos = self.player.get_position() if hasattr(self.player, "get_position") else int((getattr(self.player, "position", 0) or 0) // 1000)
                rem = max(0, curr_item.duration - pos)
                total_duration_sec += rem

        loop_mode = loop_label(self.player) if self.player else "Off"

        # Header: the now-playing line is the status
        if self.player and self.player.current:
            curr: Track = Track.from_playable(self.player.current, guild_id=self.guild_id)
            status = f"**Now Playing:** [{curr.title}]({curr.uri}) `[{format_duration(curr.duration)}]`"
        else:
            status = "**Nothing is playing.** Add tracks with `/play`."
        container.add_item(module_header("Track Queue", "music", status))
        container.add_item(discord.ui.Separator(visible=True))

        # Queued tracks on current page
        if total_tracks == 0:
            container.add_item(discord.ui.TextDisplay(empty_hint("Queue is empty. Add tracks with `/play`.")))
        else:
            start_idx = self.page * self.ITEMS_PER_PAGE
            end_idx = min(start_idx + self.ITEMS_PER_PAGE, total_tracks)
            page_tracks = tracks[start_idx:end_idx]

            lines = []
            for i, trk in enumerate(page_tracks):
                track_num = start_idx + i + 1
                lines.append(f"`{track_num}.` **[{trk.title}]({trk.uri})** `[{format_duration(trk.duration)}]`")

            container.add_item(discord.ui.TextDisplay("\n".join(lines)))

        notice = self.take_notice()
        if notice:
            container.add_item(notice)
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay(f"-# Page {self.page + 1}/{max_pages} • {total_tracks} tracks ({format_duration(total_duration_sec)}) • Loop: {loop_mode}"))

        # Row 1: Unified Navigation & Action Buttons
        row_nav = discord.ui.ActionRow()

        btn_prev = discord.ui.Button(
            emoji=icon("prev"),
            style=discord.ButtonStyle.secondary,
            disabled=self.page <= 0,
            custom_id="queue_prev",
        )
        btn_prev.callback = self._prev_page
        row_nav.add_item(btn_prev)

        btn_page_num = discord.ui.Button(
            label=f"{self.page + 1} / {max_pages}",
            emoji=icon("queue"),
            style=discord.ButtonStyle.secondary,
            disabled=True,
            custom_id="queue_page_num",
        )
        row_nav.add_item(btn_page_num)

        btn_next = discord.ui.Button(
            emoji=icon("forward"),
            style=discord.ButtonStyle.secondary,
            disabled=self.page >= max_pages - 1,
            custom_id="queue_next",
        )
        btn_next.callback = self._next_page
        row_nav.add_item(btn_next)

        btn_shuffle = discord.ui.Button(
            label="Shuffle",
            emoji=icon("shuffle"),
            style=discord.ButtonStyle.secondary,
            disabled=total_tracks < 2,
            custom_id="queue_shuffle",
        )
        btn_shuffle.callback = self._on_shuffle
        row_nav.add_item(btn_shuffle)

        btn_clear = discord.ui.Button(
            label="Clear",
            emoji=icon("trash"),
            style=discord.ButtonStyle.danger,
            disabled=total_tracks == 0,
            custom_id="queue_clear",
        )
        btn_clear.callback = self._on_clear
        row_nav.add_item(btn_clear)

        container.add_item(row_nav)

        has_songs = bool(self.player and (self.player.current or total_tracks))
        btn_save = discord.ui.Button(
            label="Save as playlist",
            emoji=icon("listplus"),
            style=discord.ButtonStyle.secondary,
            disabled=not has_songs,
            custom_id="queue_save",
        )
        btn_save.callback = self._on_save_playlist
        container.add_item(discord.ui.ActionRow(btn_save))

        # Row 2: Remove Track Dropdown (if page has items)
        if total_tracks > 0:
            start_idx = self.page * self.ITEMS_PER_PAGE
            end_idx = min(start_idx + self.ITEMS_PER_PAGE, total_tracks)
            page_tracks = tracks[start_idx:end_idx]

            options = []
            for i, trk in enumerate(page_tracks):
                global_idx = start_idx + i
                title_label = sanitize_title(trk.title, guild_id=self.guild_id)
                author_label = sanitize_title(trk.author, guild_id=self.guild_id)
                label = f"{global_idx + 1}. {title_label}"[:100]
                desc = f"By {author_label}"[:100]
                options.append(
                    discord.SelectOption(
                        label=label or f"Track {global_idx + 1}",
                        value=f"{global_idx}:{getattr(trk, 'identifier', '')}"[:100],
                        description=desc or "Unknown Artist",
                    )
                )

            if options:
                row_remove = discord.ui.ActionRow()
                select_remove = discord.ui.Select(
                    placeholder="Remove a track...",
                    options=options,
                    min_values=1,
                    max_values=1,
                )
                select_remove.callback = self._on_remove_selected
                row_remove.add_item(select_remove)
                container.add_item(row_remove)

        self.add_item(container)

    async def _verify_voice_membership(self, interaction: discord.Interaction) -> bool:
        if not interaction.user or not isinstance(interaction.user, discord.Member):
            return False

        if not interaction.user.voice or not interaction.user.voice.channel:
            err = create_v2_card_view(
                title="Voice Channel Required",
                description="Join a voice channel to modify the queue.",
            )
            await interaction.response.send_message(view=err, ephemeral=True)
            return False

        ch = getattr(self.player, "channel", None) or getattr(self.player, "voice_channel", None)
        if ch and interaction.user.voice.channel.id != ch.id:
            err = create_v2_card_view(
                title="Wrong Voice Channel",
                description=f"Join <#{ch.id}> to modify the queue.",
            )
            await interaction.response.send_message(view=err, ephemeral=True)
            return False

        return True

    async def _can_edit_queue(self, interaction: discord.Interaction) -> bool:
        """Clear/shuffle: requester of every queued track, Manage Server, or 2 or fewer listeners."""
        if _active_listeners(self.player) <= 2:
            return True
        allowed, _ = perm_check(
            interaction.user, MODULE, "components", "queue_edit",
            record_owner_id=_queue_owner_id(self.player, interaction.user.id),
        )
        if not allowed:
            err = create_v2_card_view(
                title="Not Allowed",
                description="Only the member who queued these tracks or someone with **Manage Server** can do this while more than 2 people are listening.",
            )
            await interaction.response.send_message(view=err, ephemeral=True)
        return allowed

    def _sync_booth(self) -> None:
        cog = self.bot.get_cog("Music")
        if cog and hasattr(cog, "_update_music_booth"):
            self.bot.loop.create_task(cog._update_music_booth(self.guild_id))

    async def _on_save_playlist(self, interaction: discord.Interaction) -> None:
        """Adds the current song and the whole queue to one of the clicker's playlists."""
        from cogs.music.playlist_ui import AddToPlaylistView, track_row

        songs = ([self.player.current] if self.player and self.player.current else []) + list(getattr(self.player, "queue", []) or [])
        if not songs:
            await interaction.response.defer()
            return
        view = AddToPlaylistView(self.bot, interaction.user.id, [track_row(t) for t in songs],
                                 f"{len(songs)} song{'s' if len(songs) != 1 else ''} from the queue", self.guild_id)
        await interaction.response.send_message(view=await view.refresh(), ephemeral=True)

    async def _prev_page(self, interaction: discord.Interaction) -> None:
        self.page -= 1
        self.build_components()
        await interaction.response.edit_message(view=self)

    async def _next_page(self, interaction: discord.Interaction) -> None:
        self.page += 1
        self.build_components()
        await interaction.response.edit_message(view=self)

    async def _on_shuffle(self, interaction: discord.Interaction) -> None:
        if not await self._verify_voice_membership(interaction):
            return

        if not self.player or len(self.player.queue) < 2:
            err = create_v2_card_view(title="Cannot Shuffle", description="Queue needs at least 2 tracks.")
            await interaction.response.send_message(view=err, ephemeral=True)
            return
        if not await self._can_edit_queue(interaction):
            return

        if hasattr(self.player.queue, "shuffle"):
            self.player.queue.shuffle()
        elif hasattr(self.player, "shuffle"):
            self.player.shuffle()
        self.notice = "Queue shuffled."
        self.build_components()
        await interaction.response.edit_message(view=self)
        self._sync_booth()

    async def _on_clear(self, interaction: discord.Interaction) -> None:
        if not await self._verify_voice_membership(interaction):
            return

        if not self.player or len(self.player.queue) == 0:
            err = create_v2_card_view(title="Queue Empty", description="Queue is already empty.")
            await interaction.response.send_message(view=err, ephemeral=True)
            return
        if not await self._can_edit_queue(interaction):
            return

        count = len(self.player.queue)
        confirmed = await confirm_in_place(
            interaction,
            f"This removes all {count} queued tracks. The current song keeps playing.",
            confirm_label="Clear queue",
            title="Clear the queue?",
        )
        if confirmed and self.player:
            self.player.queue.clear()
            self.notice = "Queue cleared."
        self.build_components()
        await interaction.edit_original_response(view=self)
        if confirmed:
            self._sync_booth()

    async def _on_remove_selected(self, interaction: discord.Interaction) -> None:
        if not await self._verify_voice_membership(interaction):
            return

        if not self.player:
            await interaction.response.defer()
            return

        values = interaction.data.get("values", [])
        if not values:
            await interaction.response.defer()
            return

        try:
            raw_idx, _, identifier = str(values[0]).partition(":")
            target_idx = int(raw_idx)
            queue = list(self.player.queue)
            # The queue may have moved since the menu was built: find the picked track by its identifier.
            if identifier and not (0 <= target_idx < len(queue) and getattr(queue[target_idx], "identifier", "") == identifier):
                target_idx = next((i for i, t in enumerate(queue) if getattr(t, "identifier", "") == identifier), -1)
            if 0 <= target_idx < len(queue):
                track_owner = Track.from_playable(queue[target_idx]).requester_id
                if track_owner != interaction.user.id and _active_listeners(self.player) > 2:
                    allowed, _ = perm_check(interaction.user, MODULE, "components", "queue_edit")
                    if not allowed:
                        err = create_v2_card_view(
                            title="Not Allowed",
                            description="Only the member who queued this track or someone with **Manage Server** can remove it while more than 2 people are listening.",
                        )
                        await interaction.response.send_message(view=err, ephemeral=True)
                        return
                if hasattr(self.player.queue, "delete"):
                    self.player.queue.delete(target_idx)
                else:
                    del self.player.queue[target_idx]
                self.notice = "Track removed."
                self.build_components()
                await interaction.response.edit_message(view=self)
                self._sync_booth()
            else:
                self.build_components()
                await interaction.response.edit_message(view=self)
        except Exception:
            await interaction.response.defer()


# =====================================================================
# 4. MUSIC LEADERBOARD VIEW (Two-Tab Dropdown / Select Menu)
# =====================================================================

class MusicLeaderboardView(ModernV2LayoutView):
    """
    Leaderboard browser for Top Listeners (Default) and Top Songs with rendered image cards.
    Supports server and discord (global) scopes.
    """

    def __init__(
        self,
        bot: commands.Bot,
        guild: Optional[discord.Guild],
        listeners_data: List[Dict[str, Any]],
        songs_data: List[Dict[str, Any]],
        view_mode: str = "listeners",  # "listeners" | "songs"
        scope: str = "server",  # "server" | "discord"
        opener_id: Optional[int] = None,
    ):
        super().__init__(timeout=600.0)
        self.bot = bot
        self.guild = guild
        self.listeners_data = listeners_data
        self.songs_data = songs_data
        self.view_mode = view_mode
        self.scope = scope
        self.opener_id = opener_id
        self.image_gen = ImageGenerator()
        self.build_components()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.opener_id and interaction.user.id != self.opener_id:
            await interaction.response.send_message("This leaderboard view is for the command caller.", ephemeral=True)
            return False
        return True

    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container()

        is_global = (self.scope == "discord")
        scope_title = "Global" if is_global else "Server"
        where = "across Discord" if is_global else "in this server"
        status = (
            f"**Top listeners {where}.** Switch to Top Songs below."
            if self.view_mode == "listeners" else
            f"**Most played songs {where}.** Switch to Top Listeners below."
        )
        container.add_item(module_header("Music Leaderboard", "music", status))

        # Image Card MediaGallery
        container.add_item(
            discord.ui.MediaGallery(
                discord.MediaGalleryItem("attachment://music_leaderboard.png")
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        # Select menu row
        row_select = discord.ui.ActionRow()
        menu = discord.ui.Select(
            placeholder="Switch Leaderboard View...",
            options=[
                discord.SelectOption(
                    label="Top Listeners",
                    value="listeners",
                    description=f"Members with the most listening time ({scope_title.lower()})",
                    emoji=icon("headphones"),
                    default=(self.view_mode == "listeners"),
                ),
                discord.SelectOption(
                    label="Top Songs",
                    value="songs",
                    description="Most played tracks across Discord" if is_global else "Most played tracks in this server",
                    emoji=icon("music"),
                    default=(self.view_mode == "songs"),
                ),
            ],
            min_values=1,
            max_values=1,
            custom_id="music_lb_select",
        )
        menu.callback = self._on_switch_mode
        row_select.add_item(menu)
        container.add_item(row_select)
        self.add_item(container)

    async def render_current_card(self) -> io.BytesIO:
        is_global = (self.scope == "discord")
        guild_name = self.guild.name if self.guild else "Discord"

        async def fetch_avatar_and_name(uid: int) -> Tuple[Optional[bytes], str]:
            member = await resolve_member(self.guild, uid) if self.guild else None
            user = member or self.bot.get_user(uid)
            if not user:
                try:
                    user = await self.bot.fetch_user(uid)
                except Exception:
                    user = None
            name = user.display_name if user else f"User {uid}"
            av_bytes = None
            if user:
                try:
                    av_bytes = await user.display_avatar.with_format("png").with_size(64).read()
                except Exception:
                    try:
                        av_bytes = await user.display_avatar.read()
                    except Exception:
                        av_bytes = None
            return av_bytes, name

        if self.view_mode == "listeners":
            max_mins = max(1, self.listeners_data[0]["total_minutes"]) if self.listeners_data and self.listeners_data[0].get("total_minutes", 0) > 0 else 1
            user_info = await asyncio.gather(*[fetch_avatar_and_name(row["user_id"]) for row in self.listeners_data[:10]])

            entries: List[LeaderboardEntry] = []
            for rank, (row, (av_bytes, name)) in enumerate(zip(self.listeners_data[:10], user_info), start=1):
                plays = row.get("total_plays", 0)
                mins = row.get("total_minutes", 0)
                if mins >= 60:
                    time_str = f"{mins / 60:.1f}h"
                else:
                    time_str = f"{mins}m"
                progress = min(1.0, max(0.0, mins / max_mins)) if max_mins > 0 else 0.0

                entries.append(
                    LeaderboardEntry(
                        rank=rank,
                        name=name,
                        avatar_bytes=av_bytes,
                        primary_metric=f"{time_str} listened",
                        secondary_metric=f"{plays} plays",
                        progress=progress,
                        is_caller=(row["user_id"] == self.opener_id),
                    )
                )

            title = f"{guild_name} Music" if not is_global else "Global Music Leaderboard"
            badge = "GLOBAL LISTENERS" if is_global else "TOP LISTENERS"
            return await self.image_gen.generate_leaderboard_card(
                title=title,
                subtitle="Top Music Listeners by VC Time",
                entries=entries,
                badge_text=badge,
                caller_rank_text="Dexel Music Analytics",
                guild_name=guild_name,
                accent_color="#EB459E",
            )
        else:
            max_plays = max(1, self.songs_data[0]["play_count"]) if self.songs_data and self.songs_data[0].get("play_count", 0) > 0 else 1

            entries: List[LeaderboardEntry] = []
            for rank, row in enumerate(self.songs_data[:10], start=1):
                title_str = row.get("title", "Unknown Track")
                author_str = row.get("author", "Unknown Artist")
                plays = row.get("play_count", 0)
                progress = min(1.0, max(0.0, plays / max_plays)) if max_plays > 0 else 0.0

                entries.append(
                    LeaderboardEntry(
                        rank=rank,
                        name=title_str,
                        avatar_bytes=None,
                        primary_metric=f"{plays} plays",
                        secondary_metric=f"by {author_str}",
                        progress=progress,
                    )
                )

            title = f"{guild_name} Music" if not is_global else "Global Music Leaderboard"
            badge = "GLOBAL TOP SONGS" if is_global else "TOP SONGS"
            return await self.image_gen.generate_leaderboard_card(
                title=title,
                subtitle="Most Played Songs in Server" if not is_global else "Most Played Songs across Discord",
                entries=entries,
                badge_text=badge,
                caller_rank_text="Dexel Music Analytics",
                guild_name=guild_name,
                accent_color="#A371F7",
            )

    async def _on_switch_mode(self, interaction: discord.Interaction) -> None:
        if self.opener_id and interaction.user.id != self.opener_id:
            await interaction.response.send_message("This leaderboard view is for the command caller.", ephemeral=True)
            return
        values = interaction.data.get("values", [])
        if values and values[0] != self.view_mode:
            self.view_mode = values[0]
            await interaction.response.defer()
            self.build_components()
            buf = await self.render_current_card()
            file = discord.File(buf, filename="music_leaderboard.png")
            await interaction.edit_original_response(attachments=[file], view=self)
        else:
            await interaction.response.defer()


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
