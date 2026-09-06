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
from utils.ui import COLOR_DEFAULT, ModernV2LayoutView, create_v2_card_view

logger = logging.getLogger("dexel.music.ui")


def sanitize_title(text: Optional[str]) -> str:
    """Sanitizes track titles and artist names to prevent markdown syntax breakage and empty labels."""
    if not text:
        return "Unknown Track"
    cleaned = str(text).replace("[", "(").replace("]", ")").replace("`", "'").replace("*", "").replace("_", " ")
    cleaned = " ".join(cleaned.split())
    return cleaned[:100] or "Unknown Track"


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
    source: str = "YouTube"
    is_stream: bool = False
    raw_playable: Optional[Any] = None

    @classmethod
    def from_playable(cls, p: Any, requester_id: int = 0, requester_name: str = "Unknown") -> "Track":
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
        source = getattr(p, "source", "YouTube")
        if isinstance(source, str):
            source = source.title()
        length_ms = getattr(p, "length", 0) or 0
        is_stream = bool(getattr(p, "is_stream", False) or (length_ms <= 0))
        raw_title = getattr(p, "title", "Unknown Track") or "Unknown Track"
        raw_author = getattr(p, "author", "Unknown Artist") or "Unknown Artist"
        return cls(
            title=sanitize_title(str(raw_title)),
            author=sanitize_title(str(raw_author)),
            duration=int(length_ms // 1000),
            uri=getattr(p, "uri", ""),
            stream_url="",
            artwork=getattr(p, "artwork", None),
            requester_id=req_id,
            requester_name=sanitize_title(str(req_name)),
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
        self.skip_votes = skip_votes if skip_votes is not None else set()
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

    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container()  # No container accent color

        guild = self.bot.get_guild(self.guild_id)

        # Transition Shade State
        if self.transition_state:
            shade_header = f"### Music Booth\n*{self.transition_state}*"
            container.add_item(discord.ui.TextDisplay(shade_header))
            container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay("-# Buffering audio stream..."))
            self.add_item(container)
            return

        # Active Playback State
        if self.player and self.player.current:
            track: Track = Track.from_playable(self.player.current)
            title = track.title or "Unknown Track"
            author = track.author or "Unknown Artist"
            is_paused = getattr(self.player, "is_paused", False) or getattr(self.player, "paused", False)
            is_looping = getattr(self.player, "loop_mode", "off") == "queue"

            pos = self.player.get_position() if hasattr(self.player, "get_position") else int((getattr(self.player, "position", 0) or 0) // 1000)
            progress_bar = create_progress_bar(pos, track.duration)

            status_label = "Paused" if is_paused else "Now Playing"
            header_text = f"### [{title}]({track.uri})\n*{author}*"

            if track.artwork:
                container.add_item(
                    discord.ui.Section(
                        discord.ui.TextDisplay(header_text),
                        accessory=discord.ui.Thumbnail(track.artwork),
                    )
                )
            else:
                container.add_item(discord.ui.TextDisplay(header_text))

            container.add_item(discord.ui.Separator(visible=True))

            # Progress Bar
            container.add_item(discord.ui.TextDisplay(progress_bar))

            # Subtle metadata line
            loop_str = "Queue" if is_looping else "Off"
            vol_val = getattr(self.player, "volume", 100)
            vol_display = max(0, min(1000, int(vol_val if vol_val is not None else 100)))

            active_fx = getattr(self.player, "active_filter_name", "Normal")

            queue_tracks = [Track.from_playable(t) for t in self.player.queue] if hasattr(self.player, "queue") else []
            queue_len = len(queue_tracks)

            meta_items = [
                f"State: `{status_label}`",
                f"Requester: `{track.requester_name}`",
                f"Vol: `{vol_display}%`",
                f"Loop: `{loop_str}`",
                f"Effect: `{active_fx}`",
            ]
            if queue_len > 0:
                meta_items.append(f"Queue: `{queue_len}`")

            container.add_item(discord.ui.TextDisplay(f"-# {' • '.join(meta_items)}"))

            # Next track preview
            if queue_len > 0:
                next_trk = queue_tracks[0]
                next_text = f"-# Next: [{next_trk.title}]({next_trk.uri}) `[{format_duration(next_trk.duration)}]`"
                if queue_len > 1:
                    next_text += f" *(+{queue_len - 1} more)*"
                container.add_item(discord.ui.TextDisplay(next_text))

        else:
            # Clean Idle State
            idle_header = "### Music Booth\n*Ready for music*"
            if guild and guild.icon:
                container.add_item(
                    discord.ui.Section(
                        discord.ui.TextDisplay(idle_header),
                        accessory=discord.ui.Thumbnail(guild.icon.url),
                    )
                )
            else:
                container.add_item(discord.ui.TextDisplay(idle_header))

            container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay("-# Play a song with `/play <query>` to begin streaming."))

        container.add_item(discord.ui.Separator(visible=True))

        has_player = bool(self.player and self.player.current)
        is_paused = (getattr(self.player, "is_paused", False) or getattr(self.player, "paused", False)) if has_player else False
        is_looping = (getattr(self.player, "loop_mode", "off") == "queue") if has_player else False
        has_history = bool(self.player and len(getattr(self.player, "history", [])) > 0)

        # Control Buttons Row 1: Playback Navigation
        row1 = discord.ui.ActionRow()

        # 1. Previous Track
        btn_prev = discord.ui.Button(
            label="⏮",
            style=discord.ButtonStyle.secondary,
            disabled=not (has_player and has_history),
            custom_id=f"music_prev_{self.guild_id}",
        )
        btn_prev.callback = self._on_prev
        row1.add_item(btn_prev)

        # 2. Play / Pause
        btn_play_pause = discord.ui.Button(
            label="▶" if is_paused else "❚❚",
            style=discord.ButtonStyle.primary if is_paused else discord.ButtonStyle.secondary,
            disabled=not has_player,
            custom_id=f"music_playpause_{self.guild_id}",
        )
        btn_play_pause.callback = self._on_play_pause
        row1.add_item(btn_play_pause)

        # 3. Skip (with Vote Skip count if active)
        vote_label = "⏭"
        if has_player and self.skip_votes and len(self.skip_votes) > 0:
            listeners = self._get_active_listeners_count()
            required = max(1, math.ceil(listeners * 0.5))
            vote_label = f"⏭ ({len(self.skip_votes)}/{required})"

        btn_skip = discord.ui.Button(
            label=vote_label,
            style=discord.ButtonStyle.secondary,
            disabled=not has_player,
            custom_id=f"music_skip_{self.guild_id}",
        )
        btn_skip.callback = self._on_skip
        row1.add_item(btn_skip)

        # 4. Loop Toggle
        btn_loop = discord.ui.Button(
            label="Loop: On" if is_looping else "Loop",
            style=discord.ButtonStyle.primary if is_looping else discord.ButtonStyle.secondary,
            disabled=not has_player,
            custom_id=f"music_loop_{self.guild_id}",
        )
        btn_loop.callback = self._on_loop
        row1.add_item(btn_loop)

        # 5. Queue View
        btn_queue = discord.ui.Button(
            label="Queue",
            style=discord.ButtonStyle.secondary,
            custom_id=f"music_queue_{self.guild_id}",
        )
        btn_queue.callback = self._on_queue_button
        row1.add_item(btn_queue)

        # Control Buttons Row 2: Volume & Audio Effects
        row2 = discord.ui.ActionRow()

        # 6. Volume Down (-10%)
        btn_vol_down = discord.ui.Button(
            label="Vol -",
            style=discord.ButtonStyle.secondary,
            disabled=not has_player,
            custom_id=f"music_voldown_{self.guild_id}",
        )
        btn_vol_down.callback = self._on_vol_down
        row2.add_item(btn_vol_down)

        # 7. Volume Up (+10%)
        btn_vol_up = discord.ui.Button(
            label="Vol +",
            style=discord.ButtonStyle.secondary,
            disabled=not has_player,
            custom_id=f"music_volup_{self.guild_id}",
        )
        btn_vol_up.callback = self._on_vol_up
        row2.add_item(btn_vol_up)

        # 8. Exact Volume Modal
        btn_vol_modal = discord.ui.Button(
            label="Volume",
            style=discord.ButtonStyle.secondary,
            disabled=not has_player,
            custom_id=f"music_volmodal_{self.guild_id}",
        )
        btn_vol_modal.callback = self._on_vol_modal
        row2.add_item(btn_vol_modal)

        # 9. Audio Effects Button
        btn_effects = discord.ui.Button(
            label="Effects",
            style=discord.ButtonStyle.secondary,
            disabled=not has_player,
            custom_id=f"music_effects_{self.guild_id}",
        )
        btn_effects.callback = self._on_effects_button
        row2.add_item(btn_effects)

        container.add_item(row1)
        container.add_item(row2)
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

        if not self.player or not self.player.current:
            await interaction.response.defer()
            return

        curr_track = Track.from_playable(self.player.current)
        is_requester = (curr_track.requester_id == interaction.user.id and curr_track.requester_id != 0)
        is_admin = interaction.user.guild_permissions.manage_guild or interaction.user.guild_permissions.administrator
        listeners = self._get_active_listeners_count()
        required_votes = max(1, math.ceil(listeners * 0.5))

        # Admin, Requester, or Solo -> Immediate Skip with 1.5s shade
        if is_admin or is_requester or listeners <= 1:
            await interaction.response.defer()
            self.skip_votes.clear()

            # 1.5s shade transition
            self.update_state(transition_state="Skipping track...")
            try:
                await interaction.edit_original_response(view=self)
            except Exception:
                if interaction.message:
                    try:
                        await interaction.message.edit(view=self)
                    except Exception:
                        pass

            if hasattr(self.player, "skip_track"):
                await self.player.skip_track()
            else:
                await self.player.skip()
            return

        # Democratic Vote Skip
        if interaction.user.id in self.skip_votes:
            err = create_v2_card_view(
                title="Already Voted",
                description=f"Skip vote recorded ({len(self.skip_votes)}/{required_votes} votes needed).",
            )
            await interaction.response.send_message(view=err, ephemeral=True)
            return

        await interaction.response.defer()
        self.skip_votes.add(interaction.user.id)
        if len(self.skip_votes) >= required_votes:
            self.skip_votes.clear()
            self.update_state(transition_state="Skipping track...")
            try:
                await interaction.edit_original_response(view=self)
            except Exception:
                if interaction.message:
                    try:
                        await interaction.message.edit(view=self)
                    except Exception:
                        pass

            if hasattr(self.player, "skip_track"):
                await self.player.skip_track()
            else:
                await self.player.skip()
            return

        self.build_components()
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            if interaction.message:
                try:
                    await interaction.message.edit(view=self)
                except Exception:
                    pass

        if len(self.skip_votes) > 0 and len(self.skip_votes) < required_votes:
            vote_card = create_v2_card_view(
                title="Skip Vote Registered",
                description=f"**{interaction.user.display_name}** voted to skip ({len(self.skip_votes)}/{required_votes}).",
            )
            await interaction.followup.send(view=vote_card, ephemeral=True)

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        if not await self._verify_voice_membership(interaction):
            return

        await interaction.response.defer()

        if not self.player or len(getattr(self.player, "history", [])) == 0:
            return

        last_track = self.player.history.pop()
        if self.player.current:
            if hasattr(self.player.queue, "put_at"):
                self.player.queue.put_at(0, self.player.current)
            else:
                self.player.queue.put(self.player.current)

        self.update_state(transition_state="Switching to previous track...")
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            if interaction.message:
                try:
                    await interaction.message.edit(view=self)
                except Exception:
                    pass

        await self.player.play(last_track, replace=True, volume=self.player.volume, add_history=False)
        cog = self.bot.get_cog("Music")
        if cog and hasattr(cog, "_schedule_shade_transition"):
            self.bot.loop.create_task(cog._schedule_shade_transition(self.guild_id, 1.5))

    async def _on_loop(self, interaction: discord.Interaction) -> None:
        if not await self._verify_voice_membership(interaction):
            return

        await interaction.response.defer()

        if not self.player:
            return

        self.player.loop_mode = "off" if getattr(self.player, "loop_mode", "off") == "queue" else "queue"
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

        values = interaction.data.get("values", [])
        if not values:
            await interaction.response.defer()
            return

        preset = values[0]
        filters = wavelink.Filters()
        filters.reset()

        if preset == "reset":
            self.player.active_filter_name = "Normal"
        elif preset == "bass_low":
            filters.equalizer.set(bands=[
                {"band": 0, "gain": 0.20},
                {"band": 1, "gain": 0.15},
                {"band": 2, "gain": 0.10},
                {"band": 3, "gain": 0.05},
            ])
            self.player.active_filter_name = "Bass Boost (Low)"
        elif preset == "bass_high":
            filters.equalizer.set(bands=[
                {"band": 0, "gain": 0.40},
                {"band": 1, "gain": 0.30},
                {"band": 2, "gain": 0.20},
                {"band": 3, "gain": 0.15},
                {"band": 4, "gain": 0.10},
            ])
            self.player.active_filter_name = "Bass Boost (High)"
        elif preset == "nightcore":
            filters.timescale.set(speed=1.3, pitch=1.3, rate=1.0)
            self.player.active_filter_name = "Nightcore"
        elif preset == "vaporwave":
            filters.timescale.set(speed=0.85, pitch=0.8, rate=1.0)
            self.player.active_filter_name = "Vaporwave"
        elif preset == "8d":
            filters.rotation.set(rotation_hz=0.2)
            self.player.active_filter_name = "8D Audio"
        elif preset == "karaoke":
            filters.karaoke.set(level=1.0, mono_level=1.0, filter_band=220.0, filter_width=100.0)
            self.player.active_filter_name = "Karaoke"
        elif preset == "tremolo":
            filters.tremolo.set(frequency=4.0, depth=0.75)
            self.player.active_filter_name = "Tremolo"
        elif preset == "vibrato":
            filters.vibrato.set(frequency=6.0, depth=0.75)
            self.player.active_filter_name = "Vibrato"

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

        tracks = [Track.from_playable(t) for t in self.player.queue] if (self.player and hasattr(self.player, "queue")) else []
        total_tracks = len(tracks)
        max_pages = max(1, math.ceil(total_tracks / self.ITEMS_PER_PAGE))
        self.page = max(0, min(self.page, max_pages - 1))

        total_duration_sec = sum(t.duration for t in tracks if t.duration > 0)
        if self.player and self.player.current:
            curr_item: Track = Track.from_playable(self.player.current)
            if curr_item.duration > 0:
                pos = self.player.get_position() if hasattr(self.player, "get_position") else int((getattr(self.player, "position", 0) or 0) // 1000)
                rem = max(0, curr_item.duration - pos)
                total_duration_sec += rem

        loop_mode = "Queue" if (self.player and getattr(self.player, "loop_mode", "off") == "queue") else "Off"

        # Header without guild name
        header_text = "### Track Queue"
        container.add_item(discord.ui.TextDisplay(header_text))
        container.add_item(discord.ui.Separator(visible=True))

        # Now Playing block
        if self.player and self.player.current:
            curr: Track = Track.from_playable(self.player.current)
            np_text = f"**Now Playing:** [{curr.title}]({curr.uri}) `[{format_duration(curr.duration)}]`"
            container.add_item(discord.ui.TextDisplay(np_text))
            container.add_item(discord.ui.Separator(visible=True))

        # Queued tracks on current page
        if total_tracks == 0:
            container.add_item(discord.ui.TextDisplay("*Queue is empty. Add tracks using `/play`.*"))
        else:
            start_idx = self.page * self.ITEMS_PER_PAGE
            end_idx = min(start_idx + self.ITEMS_PER_PAGE, total_tracks)
            page_tracks = tracks[start_idx:end_idx]

            lines = []
            for i, trk in enumerate(page_tracks):
                track_num = start_idx + i + 1
                lines.append(f"`{track_num}.` **[{trk.title}]({trk.uri})** `[{format_duration(trk.duration)}]`")

            container.add_item(discord.ui.TextDisplay("\n".join(lines)))

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay(f"-# Page {self.page + 1}/{max_pages} • {total_tracks} tracks ({format_duration(total_duration_sec)}) • Loop: {loop_mode}"))

        # Row 1: Unified Navigation & Action Buttons
        row_nav = discord.ui.ActionRow()

        btn_prev = discord.ui.Button(
            label="◀",
            style=discord.ButtonStyle.secondary,
            disabled=self.page <= 0,
            custom_id="queue_prev",
        )
        btn_prev.callback = self._prev_page
        row_nav.add_item(btn_prev)

        btn_page_num = discord.ui.Button(
            label=f"{self.page + 1} / {max_pages}",
            style=discord.ButtonStyle.secondary,
            disabled=True,
            custom_id="queue_page_num",
        )
        row_nav.add_item(btn_page_num)

        btn_next = discord.ui.Button(
            label="▶",
            style=discord.ButtonStyle.secondary,
            disabled=self.page >= max_pages - 1,
            custom_id="queue_next",
        )
        btn_next.callback = self._next_page
        row_nav.add_item(btn_next)

        btn_shuffle = discord.ui.Button(
            label="Shuffle",
            style=discord.ButtonStyle.secondary,
            disabled=total_tracks < 2,
            custom_id="queue_shuffle",
        )
        btn_shuffle.callback = self._on_shuffle
        row_nav.add_item(btn_shuffle)

        btn_clear = discord.ui.Button(
            label="Clear",
            style=discord.ButtonStyle.danger,
            disabled=total_tracks == 0,
            custom_id="queue_clear",
        )
        btn_clear.callback = self._on_clear
        row_nav.add_item(btn_clear)

        container.add_item(row_nav)

        # Row 2: Remove Track Dropdown (if page has items)
        if total_tracks > 0:
            start_idx = self.page * self.ITEMS_PER_PAGE
            end_idx = min(start_idx + self.ITEMS_PER_PAGE, total_tracks)
            page_tracks = tracks[start_idx:end_idx]

            options = []
            for i, trk in enumerate(page_tracks):
                global_idx = start_idx + i
                title_label = sanitize_title(trk.title)
                author_label = sanitize_title(trk.author)
                label = f"{global_idx + 1}. {title_label}"[:100]
                desc = f"By {author_label}"[:100]
                options.append(
                    discord.SelectOption(
                        label=label or f"Track {global_idx + 1}",
                        value=str(global_idx),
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

    def _sync_booth(self) -> None:
        cog = self.bot.get_cog("Music")
        if cog and hasattr(cog, "_update_music_booth"):
            self.bot.loop.create_task(cog._update_music_booth(self.guild_id))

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

        if hasattr(self.player.queue, "shuffle"):
            self.player.queue.shuffle()
        elif hasattr(self.player, "shuffle"):
            self.player.shuffle()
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

        self.player.queue.clear()
        self.build_components()
        await interaction.response.edit_message(view=self)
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
            target_idx = int(values[0])
            if 0 <= target_idx < len(self.player.queue):
                if hasattr(self.player.queue, "delete"):
                    self.player.queue.delete(target_idx)
                else:
                    del self.player.queue[target_idx]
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
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Image Card MediaGallery
        container.add_item(
            discord.ui.MediaGallery(
                discord.MediaGalleryItem("attachment://music_leaderboard.png")
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        is_global = (self.scope == "discord")
        scope_title = "Global" if is_global else "Server"

        # Select menu row
        row_select = discord.ui.ActionRow()
        menu = discord.ui.Select(
            placeholder="Switch Leaderboard View...",
            options=[
                discord.SelectOption(
                    label="Top Listeners",
                    value="listeners",
                    description=f"Members with the most listening time ({scope_title.lower()})",
                    emoji="🎧",
                    default=(self.view_mode == "listeners"),
                ),
                discord.SelectOption(
                    label="Top Songs",
                    value="songs",
                    description="Most played tracks across Discord" if is_global else "Most played tracks in this server",
                    emoji="🎵",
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
            member = self.guild.get_member(uid) if self.guild else None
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
