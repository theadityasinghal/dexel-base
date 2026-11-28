import asyncio
import json
import logging
import math
import random
import re
import time
import urllib.parse
from typing import Any, Dict, List, Literal, Optional, Set, Tuple, cast

import aiohttp
import discord
import hyperparams
from discord import app_commands
from discord.ext import commands, tasks
import wavelink

from config import config
from utils import importers
from utils import lyrics as lyr
from utils import saavn
from utils.db import DatabaseManager
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.ui import create_v2_card_view
from utils.voice.music_state import build_music_payload, parse_music_payload
from utils.voice.resume import ResumeSaver, humans_in, run_once_after_ready
from cogs.music.music_ui import (
    MusicBoothView,
    DJBoothView,
    QueueView,
    LikedSongsView,
    MusicAudioControlsView,
    MusicLeaderboardView,
    Track,
    format_duration,
    _active_listeners,
    filters_for_preset,
)
from utils.permissions import check as perm_check

logger = logging.getLogger("dexel.music")

AUTOPLAY_SECONDS = hyperparams.MUSIC_AUTOPLAY_SECONDS

# Idle stay: once nothing is playing (queue ended, paused, or nobody listening), Dexel leaves this
# long after the last music interaction, or after it went idle if that was later.
STAY_SECONDS = hyperparams.MUSIC_STAY_SECONDS
STAY_CHECK_EVERY = 15.0
MUSIC_COMMANDS = {"play", "skip", "queue", "music", "playlist"}

PLAY_ROWS_CAP = 1000  # songs queued at once from a playlist, liked songs or history
LOAD_CHUNK = 8  # parallel Lavalink loads while queueing saved songs
IMPORT_PROGRESS_EVERY = 3.0  # seconds between progress card edits

# Booth live updates (playbar and lyrics), kept well inside Discord's edit rate limits.
BOOTH_MIN_GAP = 2.5  # never edit one booth more often than this
BOOTH_PROGRESS_EVERY = 10.0  # playbar refresh when no lyric line changed
BOOTH_EDITS_PER_TICK = 10  # across all servers, per second
BOOTH_BACKOFF = 30.0  # after a 429 on a booth


class DexelPlayer(wavelink.Player):
    """Custom Wavelink player for Dexel with automatic UI updates, queue state, and audio FX."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if "nodes" not in kwargs or not kwargs.get("nodes"):
            primary = wavelink.Pool.nodes.get("primary-lavalink-v4")
            if primary and primary.status is wavelink.NodeStatus.CONNECTED:
                kwargs["nodes"] = [primary]
        super().__init__(*args, **kwargs)
        self.cog: Optional[Any] = None
        self.history: List[wavelink.Playable] = []
        self.loop_mode: str = "off"  # "off" | "queue" | "song"
        self.active_filter_name: str = "Normal"
        self.active_filter_key: str = "reset"  # booth preset key, saved for restart resume
        # Autoplay is per session: a time.monotonic() deadline, 0 when off.
        self.autoplay_until: float = 0.0
        # Live lyrics on the booth, per session.
        self.lyrics_on: bool = False
        self.lyrics: Optional[lyr.Lyrics] = None
        self.lyrics_loading: bool = False
        self.lyrics_for: str = ""  # identifier of the track `lyrics` belongs to
        # Idle stay (see STAY_SECONDS)
        self.stay_seconds: int = STAY_SECONDS
        self.last_interaction: float = time.monotonic()
        self.idle_since: float = 0.0
        self.last_history_key: str = ""

    @property
    def autoplay_on(self) -> bool:
        return self.autoplay_until > time.monotonic()

    def autoplay_left(self) -> int:
        """Seconds of autoplay left (0 when off)."""
        return max(0, int(self.autoplay_until - time.monotonic()))

    @property
    def is_paused(self) -> bool:
        return self.paused

    @property
    def voice_channel(self) -> Optional[discord.VoiceChannel | discord.StageChannel]:
        return self.channel

    def get_position(self) -> int:
        """Get playback position in seconds."""
        return int((self.position or 0) // 1000)

    async def pause(self, value: bool = True) -> None:
        """Pauses (True) or resumes (False) audio playback (default: True)."""
        try:
            await super().pause(value)
        except Exception as e:
            logger.debug(f"[Music] Player pause error: {e}")

    async def resume(self) -> None:
        """Resumes audio playback."""
        await self.pause(False)

    async def skip_track(self) -> None:
        """Skips current track, allowing on_wavelink_track_end to advance queue."""
        try:
            await self.skip(force=True)
        except Exception as e:
            logger.debug(f"[Music] Player skip error: {e}")
            if not self.queue.is_empty:
                try:
                    next_track = await self.queue.get_wait()
                    await self.play(next_track, volume=self.volume)
                except Exception:
                    pass

    async def smooth_fade_stop(self) -> None:
        """Stops audio playback and clears current session."""
        self.queue.clear()
        if self.connected:
            try:
                await self.disconnect()
            except Exception:
                pass

    def shuffle(self) -> None:
        """Shuffles the track queue."""
        self.queue.shuffle()

    def clear(self) -> None:
        """Clears all queued tracks."""
        self.queue.clear()


class Music(commands.Cog):
    """High-fidelity music streaming, live music booth, and audio queue controls."""

    music_group = app_commands.Group(
        name="music",
        description="Music streaming and music booth controls.",
        allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._config_cache: Dict[int, Dict[str, Any]] = {}
        # Skip votes per guild. Sets are cleared in place (never replaced) so open booth views share them.
        self._skip_votes: Dict[int, Set[int]] = {}
        self._status_warned: Set[int] = set()
        self._booth_last_edit: Dict[int, float] = {}
        self._booth_last_line: Dict[int, int] = {}
        self._booth_backoff: Dict[int, float] = {}
        self._booth_messages: Dict[int, discord.Message] = {}
        self._last_stay_check = 0.0
        self._booth_locks: Dict[int, asyncio.Lock] = {}
        self._connect_locks: Dict[int, asyncio.Lock] = {}
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._node_sessions: List[aiohttp.ClientSession] = []
        self._autocomplete_cache: Dict[str, Tuple[float, List[saavn.SaavnSong]]] = {}
        # Restart resume: guilds with a saved row, so a stopped player's row gets deleted.
        self.saver = ResumeSaver(bot, "music", self._snapshot_for)
        self._resume_guilds: Set[int] = set()

    async def _get_http_session(self) -> aiohttp.ClientSession:
        """Returns a persistent aiohttp client session for fast autocomplete and API calls."""
        if self._http_session is None or self._http_session.closed:
            headers = {
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
            }
            timeout = aiohttp.ClientTimeout(total=1.2, connect=0.5)
            self._http_session = aiohttp.ClientSession(headers=headers, timeout=timeout)
        return self._http_session

    async def cog_load(self) -> None:
        """Connect to the Lavalink v4 node(s) on cog load."""
        if self.bot.user:
            await self._connect_nodes()
        if not self._booth_ticker.is_running():
            self._booth_ticker.start()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Ensure Wavelink pool is connected once the bot is ready."""
        if not wavelink.Pool.nodes:
            await self._connect_nodes()
        if run_once_after_ready(self.bot, "music"):
            self.bot.loop.create_task(self._restore_players())

    async def _connect_nodes(self) -> None:
        """Connects to the configured Lavalink v4 nodes (primary + optional fallback)."""
        if any(n.status is wavelink.NodeStatus.CONNECTED for n in wavelink.Pool.nodes.values()):
            return

        node_configs: List[tuple[str, str, str]] = []

        primary_uri = (getattr(config, "LAVALINK_URI", None) or "http://127.0.0.1:2333").strip()
        primary_pw = (getattr(config, "LAVALINK_PASSWORD", None) or "youshallnotpass").strip()
        node_configs.append(("primary-lavalink-v4", primary_uri, primary_pw))

        fallback_uri = (getattr(config, "LAVALINK_FALLBACK_URI", None) or "").strip()
        fallback_pw = (getattr(config, "LAVALINK_FALLBACK_PASSWORD", None) or "").strip()
        if fallback_uri and fallback_uri != primary_uri:
            node_configs.append(("fallback-lavalink-v4", fallback_uri, fallback_pw))

        nodes: List[wavelink.Node] = []
        for ident, uri, pw in node_configs:
            existing_node = wavelink.Pool.nodes.get(ident)
            if existing_node:
                if existing_node.status is wavelink.NodeStatus.DISCONNECTED:
                    try:
                        await existing_node._connect(client=self.bot)
                    except Exception as e:
                        logger.debug(f"[Music] Node reconnect failed for '{ident}': {e}")
            else:
                timeout = aiohttp.ClientTimeout(total=15, connect=5, sock_read=10)
                connector = aiohttp.TCPConnector(keepalive_timeout=30, enable_cleanup_closed=True)
                node_session = aiohttp.ClientSession(timeout=timeout, connector=connector)
                self._node_sessions.append(node_session)
                nodes.append(
                    wavelink.Node(
                        identifier=ident,
                        uri=uri,
                        password=pw,
                        session=node_session,
                        inactive_player_timeout=None,  # idle leaving is the stay rule in _check_stay
                        retries=5,
                    )
                )

        if nodes:
            try:
                await wavelink.Pool.connect(nodes=nodes, client=self.bot)
                logger.info(f"[Music] Wavelink pool connecting {len(nodes)} Lavalink node(s)...")
            except Exception as e:
                logger.warning(f"[Music] Error connecting Wavelink pool: {e}")

    async def _ensure_node_connected(self) -> bool:
        """Guarantees at least one Lavalink node is in CONNECTED state before loading or playing."""
        try:
            if any(n.status is wavelink.NodeStatus.CONNECTED for n in wavelink.Pool.nodes.values()):
                return True

            await self._connect_nodes()
            for _ in range(25):
                if any(n.status is wavelink.NodeStatus.CONNECTED for n in wavelink.Pool.nodes.values()):
                    return True
                await asyncio.sleep(0.2)
        except Exception as e:
            logger.debug(f"Node ensure error: {e}")
        return any(n.status is wavelink.NodeStatus.CONNECTED for n in wavelink.Pool.nodes.values())

    async def cog_unload(self) -> None:
        """Close Wavelink pool, cancel background tasks, and close HTTP sessions on unload."""
        self._booth_ticker.cancel()
        # Save every playing player before the nodes go away, so music resumes after a restart.
        for vc in list(self.bot.voice_clients):
            if isinstance(vc, DexelPlayer) and vc.guild:
                try:
                    await asyncio.wait_for(self.saver.save(vc.guild.id), timeout=3)
                except Exception:
                    logger.debug("[Music] Resume save on unload failed", exc_info=True)

        if self._http_session and not self._http_session.closed:
            try:
                await self._http_session.close()
            except Exception:
                pass
        for s in self._node_sessions:
            if s and not s.closed:
                try:
                    await s.close()
                except Exception:
                    pass
        self._node_sessions.clear()
        try:
            for node in list(wavelink.Pool.nodes.values()):
                await node.close(eject=True)
            await wavelink.Pool.close()
        except Exception:
            pass

    def votes(self, guild_id: int) -> Set[int]:
        """This guild's skip votes. Always the same set object, so booth views stay in sync."""
        return self._skip_votes.setdefault(guild_id, set())

    def required_votes(self, player: "DexelPlayer") -> int:
        """Votes needed to skip: half the listeners in the bot's voice channel, rounded up."""
        return max(1, math.ceil(_active_listeners(player) * 0.5))

    async def request_skip(self, member: discord.Member, *, refresh_booth: bool = True) -> Tuple[str, int, int]:
        """Skips the current song or records a vote to skip it.

        Requester, Manage Server, or the only listener skips at once. Anyone else votes and the
        song is skipped once half the listeners have voted. Returns (status, votes, required) where
        status is "skipped", "voted", "already" or "no_track".
        """
        player = self.get_player(member.guild.id)
        if not player or not player.current:
            return "no_track", 0, 0
        guild_id = member.guild.id
        track = Track.from_playable(player.current)
        is_requester = track.requester_id == member.id and track.requester_id != 0
        can_force, _ = perm_check(
            member, "music", "components", "skip",
            record_owner_id=track.requester_id if is_requester else None,
        )
        votes = self.votes(guild_id)
        if can_force or _active_listeners(player) <= 1:
            votes.clear()
            await player.skip_track()
            return "skipped", 0, 0

        # Only members still in the bot's channel count.
        present = {m.id for m in player.channel.members if not m.bot} if player.channel else set()
        votes.intersection_update(present)
        required = self.required_votes(player)
        if member.id in votes:
            return "already", len(votes), required
        votes.add(member.id)
        if len(votes) >= required:
            votes.clear()
            await player.skip_track()
            return "skipped", required, required
        if refresh_booth:
            await self._update_music_booth(guild_id)
        return "voted", len(votes), required

    async def _recheck_votes(self, guild_id: int, player: "DexelPlayer", left_id: int) -> None:
        """A listener left: drop their vote, and skip if the rest now reach the threshold."""
        votes = self.votes(guild_id)
        if not votes:
            return
        votes.discard(left_id)
        if votes and player.current and len(votes) >= self.required_votes(player):
            votes.clear()
            await player.skip_track()
            return
        await self._update_music_booth(guild_id)

    async def toggle_autoplay(self, player: "DexelPlayer") -> bool:
        """Turns autoplay on (for hyperparams.MUSIC_AUTOPLAY_SECONDS) or off. Returns the new state."""
        if player.autoplay_on:
            player.autoplay_until = 0.0
            return False
        player.autoplay_until = time.monotonic() + AUTOPLAY_SECONDS
        # Nothing playing (the queue already ran out): start from the last song right away.
        if player.connected and not player.current and player.queue.is_empty and player.history:
            await self._continue_autoplay(player, player.history[-1])
        return True

    async def go_back(self, player: "DexelPlayer") -> bool:
        """Plays the previous song again; the current song moves to the front of the queue."""
        if not player.history:
            return False
        last_track = player.history.pop()
        if player.loop_mode == "queue":
            # With Loop on, the previous song was already put back at the end of the queue when it
            # ended. Drop that copy, or it would play twice per lap from now on.
            prev_id = getattr(last_track, "identifier", None)
            for i in range(len(player.queue) - 1, -1, -1):
                if getattr(player.queue[i], "identifier", None) == prev_id:
                    player.queue.delete(i)
                    break
        if player.current:
            player.queue.put_at(0, player.current)
        await player.play(last_track, replace=True, volume=player.volume, add_history=False)
        return True

    async def _continue_autoplay(self, player: "DexelPlayer", seed: Optional[wavelink.Playable]) -> bool:
        """Queue ran out: play a song like `seed` if autoplay is on. Loop always wins over autoplay."""
        if not player.guild or not seed or player.loop_mode != "off":
            return False
        guild_id = player.guild.id
        if player.autoplay_until and not player.autoplay_on:
            player.autoplay_until = 0.0  # time ran out
            state = "Autoplay ended"
            await self._update_music_booth(guild_id, transition_state=state)
            self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 2.0))
            return False
        if not player.autoplay_on:
            return False
        if not (player.channel and any(not m.bot for m in player.channel.members)):
            return False
        try:
            candidate = await self._autoplay_pick(player, seed)
        except Exception as e:
            logger.warning(f"[Music] Autoplay pick failed in guild {guild_id}: {e}")
            candidate = None
        if not candidate:
            logger.info(f"[Music] Autoplay found nothing new after '{getattr(seed, 'title', '?')}' in guild {guild_id}")
            return False
        bot_id = self.bot.user.id if self.bot.user else 0
        candidate.extras = {"requester_id": bot_id, "requester_name": "Dexel Autoplay"}
        try:
            await player.play(candidate, volume=player.volume)
        except Exception as e:
            logger.warning(f"[Music] Autoplay play failed in guild {guild_id}: {e}")
            return False
        await self._update_music_booth(guild_id, transition_state="Autoplaying next track...")
        self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 1.5))
        return True

    def touch(self, guild_id: Optional[int]) -> None:
        """Someone used music: restart the idle stay clock."""
        player = self.get_player(guild_id) if guild_id else None
        if player:
            player.last_interaction = time.monotonic()

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Music commands and booth/queue buttons count as interactions for the stay rule."""
        if not interaction.guild_id:
            return
        if interaction.type is discord.InteractionType.application_command:
            name = str((interaction.data or {}).get("name", ""))
            if name in MUSIC_COMMANDS:
                self.touch(interaction.guild_id)
        elif interaction.type is discord.InteractionType.component:
            custom_id = str((interaction.data or {}).get("custom_id", ""))
            booth = self._booth_messages.get(interaction.guild_id)
            on_booth = bool(booth and interaction.message and interaction.message.id == booth.id)
            if on_booth or custom_id.startswith(("music_", "queue_")):
                self.touch(interaction.guild_id)

    def _stay_deadline(self, player: "DexelPlayer", now: float) -> Optional[float]:
        """When an idle player should leave, or None while it's playing to someone."""
        listening = bool(player.channel and any(not m.bot for m in player.channel.members))
        idle = not player.current or player.paused or not listening
        if not idle:
            player.idle_since = 0.0
            return None
        if not player.idle_since:
            player.idle_since = now
        return max(player.last_interaction, player.idle_since) + player.stay_seconds

    async def _check_stay(self, now: float) -> None:
        for vc in list(self.bot.voice_clients):
            if not isinstance(vc, DexelPlayer) or not vc.connected or not vc.guild:
                continue
            deadline = self._stay_deadline(vc, now)
            if deadline is None or now < deadline:
                continue
            guild_id = vc.guild.id
            logger.info(f"[Music] Idle stay over in guild {guild_id}; leaving voice")
            try:
                if vc.channel:
                    await self._clear_voice_status(vc.channel)
                await vc.disconnect()
            except Exception as e:
                logger.debug(f"[Music] Idle leave failed in guild {guild_id}: {e}")
            await self._update_music_booth(guild_id)

    def _get_booth_lock(self, guild_id: int) -> asyncio.Lock:
        if guild_id not in self._booth_locks:
            self._booth_locks[guild_id] = asyncio.Lock()
        return self._booth_locks[guild_id]

    def _get_connect_lock(self, guild_id: int) -> asyncio.Lock:
        if guild_id not in self._connect_locks:
            self._connect_locks[guild_id] = asyncio.Lock()
        return self._connect_locks[guild_id]

    def get_player(self, guild_id: int) -> Optional[DexelPlayer]:
        """Retrieves active DexelPlayer for a given guild."""
        guild = self.bot.get_guild(guild_id)
        if guild and isinstance(guild.voice_client, DexelPlayer):
            guild.voice_client.cog = self
            return guild.voice_client
        return None

    async def _get_db(self) -> Optional[DatabaseManager]:
        if hasattr(self.bot, "db_manager") and self.bot.db_manager:
            return self.bot.db_manager
        if hasattr(self.bot, "db_pool") and self.bot.db_pool:
            return DatabaseManager(self.bot.db_pool)
        return None

    async def get_config(self, guild_id: int) -> Dict[str, Any]:
        if guild_id in self._config_cache and isinstance(self._config_cache[guild_id], dict):
            return self._config_cache[guild_id]

        default_cfg: Dict[str, Any] = {
            "guild_id": guild_id,
            "volume": 100,
        }

        db = await self._get_db()
        if not db:
            self._config_cache[guild_id] = default_cfg
            return default_cfg

        try:
            cfg = await db.get_music_config(guild_id)
            if not isinstance(cfg, dict):
                cfg = default_cfg
            self._config_cache[guild_id] = cfg
            return cfg
        except Exception as e:
            logger.debug(f"Failed to fetch music config for guild {guild_id}: {e}")
            self._config_cache[guild_id] = default_cfg
            return default_cfg

    async def update_config(self, guild_id: int, **kwargs: Any) -> Dict[str, Any]:
        cur = await self.get_config(guild_id)
        cur.update(kwargs)
        self._config_cache[guild_id] = cur

        db = await self._get_db()
        if db:
            try:
                valid_keys = {"volume"}
                db_kwargs = {k: v for k, v in kwargs.items() if k in valid_keys}
                if db_kwargs:
                    await db.update_music_config(guild_id, **db_kwargs)
            except Exception as e:
                logger.error(f"Failed to update music config for guild {guild_id}: {e}")

        return cur

    def invalidate_config_cache(self, guild_id: int) -> None:
        self._config_cache.pop(guild_id, None)

    async def _prepare_voice_channel(
        self,
        channel: discord.VoiceChannel | discord.StageChannel,
        guild: discord.Guild,
    ) -> Tuple[bool, Optional[str]]:
        """Validates bot permissions and capacity for the target voice channel."""
        bot_member = guild.me
        if not bot_member:
            return False, "Bot identity could not be verified in this server."

        perms = channel.permissions_for(bot_member)
        if not perms.connect:
            return False, f"I need **Connect** permission to join {channel.mention}."
        if not perms.speak:
            return False, f"I need **Speak** permission in {channel.mention}."

        bot_id = self.bot.user.id if self.bot.user else 0
        human_members = [m for m in channel.members if m.id != bot_id]
        if channel.user_limit and channel.user_limit > 0 and len(human_members) >= channel.user_limit:
            if not perms.move_members and not perms.administrator:
                return False, f"Voice channel {channel.mention} is full ({len(human_members)}/{channel.user_limit})."

        return True, None

    async def _handle_stage_channel(self, guild: discord.Guild) -> None:
        """Automatically unsuppresses Dexel when joining or active in a Stage Channel."""
        bot_member = guild.me
        if not bot_member or not bot_member.voice:
            return

        ch = bot_member.voice.channel
        if isinstance(ch, discord.StageChannel) and getattr(bot_member.voice, "suppress", False):
            try:
                await bot_member.edit(suppress=False)
            except Exception:
                try:
                    await bot_member.request_to_speak()
                except Exception:
                    pass

    async def _set_voice_status(self, channel: discord.VoiceChannel | discord.StageChannel, status_text: str) -> None:
        """Sets the voice channel status banner. Needs the Set Voice Channel Status permission."""
        if not isinstance(channel, discord.VoiceChannel):
            return  # Stage channels have no status banner
        me = channel.guild.me
        if me and not channel.permissions_for(me).set_voice_channel_status:
            if channel.guild.id not in self._status_warned:
                self._status_warned.add(channel.guild.id)
                logger.info(f"[Music] No Set Voice Channel Status permission in guild {channel.guild.id}; skipping voice status")
            return
        try:
            await channel.edit(status=status_text[:100])
        except discord.HTTPException as e:
            logger.debug(f"[Music] Voice status update failed in guild {channel.guild.id}: {e}")

    async def _refresh_voice_status(self, player: Optional["DexelPlayer"]) -> None:
        """Shows the current song (and whether it is paused) as the voice channel status."""
        if not player or not player.channel:
            return
        if not player.current:
            await self._clear_voice_status(player.channel)
            return
        track = Track.from_playable(player.current)
        icon = "⏸" if player.paused else "♪"
        await self._set_voice_status(player.channel, f"{icon} {track.title} · {track.author}")

    async def _clear_voice_status(self, channel: discord.VoiceChannel | discord.StageChannel) -> None:
        """Clears the voice channel status banner."""
        if not isinstance(channel, discord.VoiceChannel):
            return
        me = channel.guild.me
        if me and not channel.permissions_for(me).set_voice_channel_status:
            return
        try:
            await channel.edit(status=None)
        except discord.HTTPException as e:
            logger.debug(f"[Music] Voice status clear failed in guild {channel.guild.id}: {e}")

    async def _schedule_shade_transition(self, guild_id: int, delay: float = 1.5) -> None:
        """Helper to pause for 1.5s shade and refresh Music Booth back to steady state."""
        try:
            await asyncio.sleep(delay)
            await self._update_music_booth(guild_id, transition_state=None)
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload) -> None:
        logger.info(f"[Lavalink] Node '{payload.node.identifier}' connected and ready on {payload.node.uri} (Resumed: {payload.resumed})")

    @commands.Cog.listener()
    async def on_wavelink_node_disconnected(self, payload: wavelink.NodeDisconnectedEventPayload) -> None:
        logger.warning(f"[Lavalink] Node '{payload.node.identifier}' disconnected ({payload.node.uri})")

    @commands.Cog.listener()
    async def on_wavelink_websocket_closed(self, payload: wavelink.WebsocketClosedEventPayload) -> None:
        logger.warning(f"[Lavalink] Voice websocket closed: code={payload.code}, reason={payload.reason}")

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """Prunes in-memory caches and background tasks when the bot leaves a guild."""
        guild_id = guild.id
        self._config_cache.pop(guild_id, None)
        self._skip_votes.pop(guild_id, None)
        self._booth_messages.pop(guild_id, None)
        self._booth_last_edit.pop(guild_id, None)
        self._booth_last_line.pop(guild_id, None)
        self._booth_backoff.pop(guild_id, None)
        self._booth_locks.pop(guild_id, None)
        self._connect_locks.pop(guild_id, None)

    @commands.Cog.listener()
    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload) -> None:
        player: Optional[DexelPlayer] = cast(Optional[DexelPlayer], payload.player)
        track: wavelink.Playable = payload.track
        if not player or not player.guild:
            return

        guild_id = player.guild.id
        player.cog = self
        self.votes(guild_id).clear()

        if player.guild:
            await self._handle_stage_channel(player.guild)

        await self._refresh_voice_status(player)
        if player.lyrics_on:
            self.bot.loop.create_task(self._load_lyrics(player))

        db = await self._get_db()
        # One row per song started (music_plays): /music history and the music stats. A song on Loop Song is
        # recorded once.
        key = str(getattr(track, "identifier", "") or getattr(track, "uri", ""))
        if db and key and not (player.loop_mode == "song" and player.last_history_key == key):
            player.last_history_key = key
            extras = getattr(track, "extras", None)
            req = extras.get("requester_id", 0) if isinstance(extras, dict) else getattr(extras, "requester_id", 0)
            bot_id = self.bot.user.id if self.bot.user else 0
            row = Track.from_playable(track)
            self.bot.loop.create_task(db.record_play_history(
                guild_id, track_key=key,
                title=str(getattr(track, "title", "") or row.title), author=str(getattr(track, "author", "") or row.author),
                uri=row.uri or "", artwork=row.artwork, duration_seconds=row.duration,
                requested_by=int(req) if req and int(req) != bot_id else None,
            ))

        # 1.5s transitional shade state on track start
        await self._update_music_booth(guild_id, transition_state="Starting playback...")
        self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 1.5))

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload) -> None:
        player: Optional[DexelPlayer] = cast(Optional[DexelPlayer], payload.player)
        track: Optional[wavelink.Playable] = payload.track
        if not player or not player.guild:
            return

        if payload.reason == "cleanup":
            return

        guild_id = player.guild.id
        player.cog = self
        self.votes(guild_id).clear()

        # Handle playback failure reasons: "loadFailed", "error"
        if payload.reason in ("loadFailed", "error"):
            logger.warning(f"[Music] Track '{getattr(track, 'title', 'Unknown')}' ended with error reason='{payload.reason}' in guild {guild_id}")

            # 1. Retry once with another JioSaavn copy of the same recording (same song on another album)
            retried = getattr(track, "_retried_fallback", False) if track else True
            if track and not retried:
                track._retried_fallback = True  # Prevent infinite loops
                try:
                    fallback_track = await self._find_alternative(track)
                    if fallback_track:
                        fallback_track._retried_fallback = True
                        fallback_track.extras = getattr(track, "extras", None)
                        logger.info(f"[Music] Recovered failed track '{track.title}' -> streaming another copy: '{fallback_track.uri}'")
                        await player.play(fallback_track, volume=player.volume)
                        await self._update_music_booth(guild_id, transition_state="Recovering alternative stream...")
                        self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 1.5))
                        return
                except Exception as e:
                    logger.debug(f"[Music] Fallback recovery error: {e}")

            # 2. If recovery failed, advance to next track in queue if available
            if not player.queue.is_empty:
                try:
                    next_track = await player.queue.get_wait()
                    await player.play(next_track, volume=player.volume)
                    t_name = getattr(track, "title", "Track")[:25]
                    await self._update_music_booth(guild_id, transition_state=f"Skipped unavailable: {t_name}")
                    self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 2.0))
                    return
                except Exception as e:
                    logger.debug(f"Failed to play next track after failed track in {guild_id}: {e}")
            else:
                if track and await self._continue_autoplay(player, track):
                    return
                if player.channel:
                    await self._clear_voice_status(player.channel)
                t_name = getattr(track, "title", "Track")[:25]
                await self._update_music_booth(guild_id, transition_state=f"Track unavailable: {t_name}")
                return

        # Loop Song: the same song again when it finishes. Next/skip ("stopped") still moves on.
        if player.loop_mode == "song" and payload.reason == "finished" and track:
            try:
                await player.play(track, volume=player.volume, add_history=False)
                return
            except Exception as e:
                logger.warning(f"[Music] Loop song replay failed in guild {guild_id}: {e}")

        if payload.reason in ("finished", "stopped") and track:
            player.history.append(track)
            if len(player.history) > 50:
                player.history.pop(0)

        if player.loop_mode == "queue" and payload.reason in ("finished", "stopped") and track:
            await player.queue.put_wait(track)

        if payload.reason == "replaced":
            await self._update_music_booth(guild_id, transition_state="Switching track...")
            self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 1.5))
            return

        if not player.queue.is_empty:
            next_track = await player.queue.get_wait()
            try:
                await player.play(next_track, volume=player.volume)
                return
            except Exception as e:
                logger.warning(f"[Music] Failed to advance track in guild {guild_id}: {e}")
                t_name = getattr(next_track, "title", "Track")[:25]
                while not player.queue.is_empty:
                    try:
                        subsequent_track = await player.queue.get_wait()
                        await player.play(subsequent_track, volume=player.volume)
                        await self._update_music_booth(guild_id, transition_state=f"Skipped unresponsive: {t_name}")
                        self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 2.0))
                        return
                    except Exception as sub_err:
                        logger.warning(f"[Music] Subsequent track advance failed in guild {guild_id}: {sub_err}")
                        t_name = getattr(subsequent_track, "title", "Track")[:25]

                if player.channel:
                    await self._clear_voice_status(player.channel)
                await self._update_music_booth(guild_id, transition_state=f"Track skipped: {t_name}")
                return
        else:
            if track and await self._continue_autoplay(player, track):
                return

            if player.channel:
                await self._clear_voice_status(player.channel)

        await self._update_music_booth(guild_id, transition_state="Ending session...")
        self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 1.5))

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: wavelink.TrackExceptionEventPayload) -> None:
        player: Optional[DexelPlayer] = cast(Optional[DexelPlayer], payload.player)
        track: Optional[wavelink.Playable] = getattr(payload, "track", None)
        logger.warning(f"[Music] Track exception in guild {getattr(player, 'guild', None)}: {payload.exception}")
        if not player or not player.guild:
            return

        guild_id = player.guild.id
        self.votes(guild_id).clear()

        # Lavalink v4 always follows a TrackExceptionEvent with a TrackEndEvent (reason "loadFailed"),
        # and on_wavelink_track_end does the retry / queue advance. Doing it here too would play twice.
        logger.debug(f"[Music] Exception on '{getattr(track, 'title', 'Unknown')}' in guild {guild_id}; recovery handled on track end.")

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: wavelink.TrackStuckEventPayload) -> None:
        player: Optional[DexelPlayer] = cast(Optional[DexelPlayer], payload.player)
        logger.warning(f"[Music] Track stuck in guild {getattr(player, 'guild', None)} (thresholdMs={payload.threshold})")
        if player and player.guild:
            guild_id = player.guild.id
            self.votes(guild_id).clear()
            if not player.queue.is_empty:
                try:
                    next_track = await player.queue.get_wait()
                    await player.play(next_track, volume=player.volume)
                except Exception as e:
                    logger.debug(f"Failed to play next track after stuck in {guild_id}: {e}")
            elif not await self._continue_autoplay(player, player.current):
                if player.channel:
                    await self._clear_voice_status(player.channel)
            await self._update_music_booth(guild_id)

    async def _update_music_booth(self, guild_id: int, transition_state: Optional[str] = None) -> None:
        """Refreshes the live Music Booth card in place under synchronization lock."""
        lock = self._get_booth_lock(guild_id)
        async with lock:
            msg = self._booth_messages.get(guild_id)
            cfg = await self.get_config(guild_id)
            player = self.get_player(guild_id)
            votes = self.votes(guild_id)

            if msg:
                try:
                    view = MusicBoothView(self.bot, guild_id, player, cfg, votes, transition_state=transition_state)
                    await msg.edit(view=view)
                    self._booth_last_edit[guild_id] = time.monotonic()
                    return
                except discord.NotFound:
                    self._booth_messages.pop(guild_id, None)
                except discord.HTTPException as e:
                    if e.status == 429:
                        self._booth_backoff[guild_id] = time.monotonic() + BOOTH_BACKOFF
                    logger.debug(f"Transient error editing Music Booth in guild {guild_id}: {e}")
                    return

    def _lyric_index(self, player: "DexelPlayer") -> int:
        found = player.lyrics
        if not (player.lyrics_on and found and found.synced):
            return -2
        pos = float(getattr(player, "position", 0) or 0) / 1000.0 + lyr.LEAD
        return lyr.line_index(found.lines, pos)

    def _due_booths(self, now: float) -> List[Tuple[float, int, int]]:
        """Booths that need a live refresh this tick, oldest edit first."""
        due = []
        for guild_id in list(self._booth_messages):
            if self._booth_backoff.get(guild_id, 0) > now:
                continue
            if self._get_booth_lock(guild_id).locked():
                continue
            player = self.get_player(guild_id)
            if not player or not player.current or player.paused:
                continue
            last = self._booth_last_edit.get(guild_id, 0.0)
            gap = now - last
            if gap < BOOTH_MIN_GAP:
                continue
            idx = self._lyric_index(player)
            if (idx != -2 and idx != self._booth_last_line.get(guild_id)) or gap >= BOOTH_PROGRESS_EVERY:
                due.append((last, guild_id, idx))
        due.sort()
        return due[:BOOTH_EDITS_PER_TICK]

    @tasks.loop(seconds=1.0)
    async def _booth_ticker(self) -> None:
        """Keeps booth playbars and lyrics moving, within a global edit budget. Also runs the idle stay check."""
        now = time.monotonic()
        if now - self._last_stay_check >= STAY_CHECK_EVERY:
            self._last_stay_check = now
            try:
                await self._check_stay(now)
            except Exception as e:
                logger.warning(f"[Music] Stay check failed: {e}")
        for _, guild_id, idx in self._due_booths(time.monotonic()):
            self._booth_last_line[guild_id] = idx
            self._booth_last_edit[guild_id] = time.monotonic()  # reserve the slot before the edit runs
            self.bot.loop.create_task(self._update_music_booth(guild_id))
        try:
            await self._tick_resume()
        except Exception as e:
            logger.debug(f"[Music] Resume save failed: {e}")

    # ---- restart resume ----

    async def _snapshot_for(self, guild_id: int):
        player = self.get_player(guild_id)
        if not player or not player.connected or not player.channel:
            self._resume_guilds.discard(guild_id)
            return None
        payload = build_music_payload(player, self._booth_messages.get(guild_id))
        if payload is None:
            self._resume_guilds.discard(guild_id)
            return None
        self._resume_guilds.add(guild_id)
        return player.channel.id, payload

    async def _tick_resume(self) -> None:
        playing = {
            vc.guild.id for vc in self.bot.voice_clients
            if isinstance(vc, DexelPlayer) and vc.guild and vc.connected
        }
        for guild_id in playing | self._resume_guilds:
            self.saver.mark(guild_id)
        await self.saver.tick()

    async def _restore_players(self) -> None:
        rows = await self.saver.load()
        if not rows:
            return
        if not await self._ensure_node_connected():
            logger.warning("[Music] No Lavalink node for restart resume")
            return
        for row in rows:
            try:
                await self._restore_player(row)
            except Exception as e:
                logger.warning(f"[Music] Could not resume in guild {row.get('guild_id')}: {e}")
                await self.saver.forget(row["guild_id"])

    async def _restore_player(self, row: Dict[str, Any]) -> None:
        guild = self.bot.get_guild(row["guild_id"])
        channel = guild.get_channel(row["channel_id"]) if guild else None
        state = parse_music_payload(row["payload"])
        if (
            guild is None
            or not isinstance(channel, (discord.VoiceChannel, discord.StageChannel))
            or state is None
            or guild.voice_client is not None
            or not humans_in(channel)
        ):
            await self.saver.forget(row["guild_id"])
            return
        registry = getattr(self.bot, "guild_registry", None)
        if registry is not None and not await registry.is_config_active(guild.id, "music"):
            await self.saver.forget(guild.id)
            return
        me = guild.me
        perms = channel.permissions_for(me) if me else None
        if not perms or not (perms.connect and perms.speak):
            await self.saver.forget(guild.id)
            return

        def playable(item: Dict[str, Any]) -> wavelink.Playable:
            track = wavelink.Playable(item["raw"])
            if item.get("extras"):
                track.extras = item["extras"]
            return track

        player = await channel.connect(cls=DexelPlayer, self_deaf=True)
        player.cog = self
        player.stay_seconds = STAY_SECONDS
        player.loop_mode = state["loop_mode"]
        player.lyrics_on = state["lyrics_on"]
        if state["autoplay_left"]:
            player.autoplay_until = time.monotonic() + state["autoplay_left"]
        filters, name = filters_for_preset(state["filter_key"])
        player.active_filter_key, player.active_filter_name = state["filter_key"], name
        for item in state["queue"]:
            try:
                player.queue.put(playable(item))
            except Exception:
                continue
        await player.play(
            playable(state["current"]),
            start=state["position_ms"],
            volume=state["volume"],
            paused=state["paused"],
            filters=filters,
            add_history=False,
        )
        await self._handle_stage_channel(guild)

        booth = state["booth"]
        if booth:
            booth_channel = guild.get_channel(booth["channel_id"])
            if booth_channel is not None and hasattr(booth_channel, "get_partial_message"):
                self._booth_messages[guild.id] = booth_channel.get_partial_message(booth["message_id"])
                await self._update_music_booth(guild.id, transition_state="Back after a restart.")
                self.bot.loop.create_task(self._schedule_shade_transition(guild.id, 3.0))
        self._resume_guilds.add(guild.id)
        logger.info(f"[Music] Resumed playback in guild {guild.id} after restart")

    @_booth_ticker.before_loop
    async def _before_booth_ticker(self) -> None:
        await self.bot.wait_until_ready()

    async def _load_lyrics(self, player: "DexelPlayer") -> None:
        """Fetches lyrics for the current song into the player and refreshes the booth."""
        current = player.current
        if not current or not player.guild:
            return
        key = str(getattr(current, "identifier", "") or getattr(current, "uri", ""))
        if player.lyrics_for == key and not player.lyrics_loading:
            return
        player.lyrics, player.lyrics_for, player.lyrics_loading = None, key, True
        try:
            session = await self._get_http_session()
            player.lyrics = await lyr.fetch(
                session,
                str(getattr(current, "title", "") or ""),
                str(getattr(current, "author", "") or ""),
                int((getattr(current, "length", 0) or 0) // 1000),
                key=key,
                saavn_id=key if str(getattr(current, "source", "")).lower() == "jiosaavn" else None,
            )
        except Exception as e:
            logger.debug(f"[Music] Lyrics fetch failed in guild {player.guild.id}: {e}")
        finally:
            player.lyrics_loading = False
        if player.current is current:
            self._booth_last_line.pop(player.guild.id, None)
            await self._update_music_booth(player.guild.id)

    async def toggle_lyrics(self, player: "DexelPlayer") -> bool:
        """Shows or hides live lyrics on the booth for this session. Returns the new state."""
        player.lyrics_on = not player.lyrics_on
        if player.guild:
            await self._update_music_booth(player.guild.id)
        if player.lyrics_on:
            await self._load_lyrics(player)
        return player.lyrics_on

    async def toggle_like(self, user_id: int, playable: Any) -> Optional[Tuple[Optional[bool], int]]:
        """Adds or removes a song in the user's liked songs. (liked, count); liked is None when full."""
        db = await self._get_db()
        if not db:
            return None
        track = Track.from_playable(playable)
        key = str(getattr(playable, "identifier", "") or track.uri)
        try:
            return await db.toggle_liked_song(
                user_id,
                track_key=key,
                title=str(getattr(playable, "title", "") or track.title)[:300],
                author=str(getattr(playable, "author", "") or track.author)[:300],
                uri=track.uri or "",
                artwork=track.artwork,
                duration_seconds=track.duration,
            )
        except Exception as e:
            logger.error(f"[Music] Liked song toggle failed for user {user_id}: {e}")
            return None

    # Alias for backward compatibility
    _update_dj_booth = _update_music_booth

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        """Drops skip votes of members who leave, and resets the session when Dexel leaves or moves."""
        guild = member.guild

        if self.bot.user and member.id == self.bot.user.id:
            if before.channel is not None and after.channel is None:
                self.votes(guild.id).clear()
                if before.channel:
                    await self._clear_voice_status(before.channel)
                player = self.get_player(guild.id)
                if player:
                    player.queue.clear()
                    player.history.clear()
                    player.loop_mode = "off"
                    player.active_filter_name = "Normal"
                    player.autoplay_until = 0.0
                    player.lyrics_on = False
                    player.lyrics = None
                    player.lyrics_for = ""
                await self._update_music_booth(guild.id)
            elif before.channel is not None and after.channel is not None and before.channel.id != after.channel.id:
                await self._clear_voice_status(before.channel)
                await self._refresh_voice_status(self.get_player(guild.id))
                if isinstance(after.channel, discord.StageChannel):
                    await self._handle_stage_channel(guild)
            elif after.channel is not None and isinstance(after.channel, discord.StageChannel):
                await self._handle_stage_channel(guild)
            return

        player = self.get_player(guild.id)
        if not player or not player.connected or not player.channel:
            return

        if (
            not member.bot
            and before.channel is not None
            and before.channel.id == player.channel.id
            and (after.channel is None or after.channel.id != before.channel.id)
        ):
            await self._recheck_votes(guild.id, player, member.id)

    async def _resolve_youtube_title(self, url: str) -> Optional[str]:
        """Resolves a YouTube video title via public oEmbed (no extraction, no bot walls)."""
        try:
            session = await self._get_http_session()
            oembed_url = f"https://www.youtube.com/oembed?url={urllib.parse.quote(url)}&format=json"
            async with session.get(oembed_url, timeout=aiohttp.ClientTimeout(total=2.0)) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    title = str(data.get("title", ""))
                    # Drop "(Official Video)", "[Lyrics]", "| Album name" style noise
                    title = re.sub(r"\(.*?\)|\[.*?\]", " ", title).split("|")[0]
                    return " ".join(title.split()) or None
        except Exception as e:
            logger.debug(f"[Music] YouTube oEmbed title resolution error: {e}")
        return None

    async def _resolve_spotify_title(self, url: str) -> Optional[str]:
        """Resolves a Spotify track title via public oEmbed."""
        try:
            session = await self._get_http_session()
            oembed_url = f"https://open.spotify.com/oembed?url={urllib.parse.quote(url)}"
            async with session.get(oembed_url, timeout=aiohttp.ClientTimeout(total=2.0)) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    return data.get("title") or None
        except Exception as e:
            logger.debug(f"[Music] Spotify oEmbed title resolution error: {e}")
        return None

    async def _load(self, identifier: str) -> Any:
        """Loads a link or LavaSrc identifier on the Lavalink node. None on failure or empty."""
        try:
            res = await wavelink.Playable.search(identifier)
        except Exception as e:
            logger.debug(f"[Music] Node load failed for '{identifier[:80]}': {e}")
            return None
        if isinstance(res, wavelink.Playlist):
            return res if res.tracks else None
        return res or None

    async def _load_song(self, song: saavn.SaavnSong) -> Optional[wavelink.Playable]:
        res = await self._load(song.link)
        if isinstance(res, list) and res:
            return res[0]
        return None

    async def _resolve_query(self, query: str) -> Tuple[Any, Optional[str]]:
        """Turns /play input into tracks from JioSaavn.

        Returns (list of Playable or a Playlist, None) or (None, error text for the user).
        - Autocomplete picks and JioSaavn links (songs, albums, playlists) load as is.
        - Spotify and YouTube song links are turned into a title, then matched on JioSaavn.
        - Free text uses the best clean match; covers, edits and other artists are refused.
        """
        q = query.strip()
        session = await self._get_http_session()
        t0 = time.perf_counter()

        if q.startswith(("http://", "https://")):
            # Lavalink fetches links itself, so a link must point at a public address (no internal services).
            from urllib.parse import urlparse

            from utils.network import check_url_safe

            safe, _reason = await check_url_safe(q)
            if not safe:
                return None, "That link can't be played."
            host = (urlparse(q).hostname or "").lower()
            if host == "jiosaavn.com" or host.endswith(".jiosaavn.com"):
                res = await self._load(q)
                return (res, None) if res else (None, "That JioSaavn link could not be loaded.")

            text: Optional[str] = None
            if "open.spotify.com" in q:
                if "/track/" not in q:
                    return None, "That Spotify link isn't a song, playlist or album."
                text = await self._resolve_spotify_title(q)
            elif "youtube.com" in q or "youtu.be" in q:
                if "list=" in q and "v=" not in q:
                    return None, "That YouTube playlist can't be imported. Use a public playlist or album."
                text = await self._resolve_youtube_title(q)
            else:
                # Direct audio file (mp3, radio stream, etc.) through the node's HTTP source
                res = await self._load(q)
                return (res, None) if res else (None, "That link is not a supported song link or audio file.")

            if not text:
                return None, "Could not read the song name from that link."
            q = text

        song, seen = await saavn.best_match(session, q)
        logger.debug(f"[Music] Resolve '{q[:50]}' -> {getattr(song, 'title', None)!r} ({seen} results, {(time.perf_counter() - t0) * 1000:.0f}ms)")
        if not song:
            if seen:
                return None, f"No exact match for `{q[:80]}` on JioSaavn, only covers or other versions. Pick a song from the list instead."
            return None, f"No results for `{q[:80]}` on JioSaavn."

        track = await self._load_song(song)
        if not track:
            return None, f"Found `{song.title[:60]}` but it could not be loaded. Try again in a moment."
        return [track], None

    async def _find_alternative(self, track: wavelink.Playable) -> Optional[wavelink.Playable]:
        """Another JioSaavn copy of the same recording, used when one copy fails to stream."""
        session = await self._get_http_session()
        try:
            alts = await saavn.alternatives(
                session,
                str(getattr(track, "title", "") or ""),
                str(getattr(track, "author", "") or ""),
                duration=int((getattr(track, "length", 0) or 0) // 1000),
                exclude_link=str(getattr(track, "uri", "") or ""),
            )
        except Exception as e:
            logger.debug(f"[Music] Alternative lookup error: {e}")
            return None
        for song in alts[:2]:
            alt = await self._load_song(song)
            if alt and alt.identifier != track.identifier:
                return alt
        return None

    async def _autoplay_pick(self, player: DexelPlayer, track: wavelink.Playable) -> Optional[wavelink.Playable]:
        """A song like `track` that hasn't played recently.

        Uses JioSaavn recommendations for the song that just ended; if that gives nothing new
        (or it isn't a JioSaavn song), tries the songs before it, then other songs by its artist.
        """
        recent = list(player.history[-30:]) + list(player.queue) + [track]
        seen_ids = {getattr(t, "identifier", "") for t in recent}
        seen_titles = {saavn.norm(getattr(t, "title", "")) for t in recent}

        def fresh(cands: List[wavelink.Playable]) -> List[wavelink.Playable]:
            return [c for c in cands if c.identifier not in seen_ids and saavn.norm(c.title) not in seen_titles]

        seeds: List[wavelink.Playable] = []
        for t in [track, *reversed(player.history[-10:])]:
            if getattr(t, "source", "") == "jiosaavn" and t.identifier not in {x.identifier for x in seeds}:
                seeds.append(t)
            if len(seeds) >= 5:
                break
        for seed in seeds:
            res = await self._load(f"jsrec:{seed.identifier}")
            recs = fresh(res.tracks if isinstance(res, wavelink.Playlist) else (res or []))
            if recs:
                return random.choice(recs[:5])

        # Fallback: other songs by the same main artist.
        artist = re.split(r",|&", str(getattr(track, "author", "") or ""))[0].strip()
        if artist:
            songs = saavn.dedupe(await saavn.search(await self._get_http_session(), artist, limit=20))
            for song in songs:
                if song.id in seen_ids or saavn.norm(song.title) in seen_titles or not song.is_clean:
                    continue
                loaded = await self._load_song(song)
                if loaded:
                    return loaded
        return None

    async def play_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        """Live JioSaavn search. Each option's value is the exact song link, so a pick plays that song."""
        query = (current or "").strip()
        if len(query) < 2:
            return []
        if query.startswith(("http://", "https://")):
            # Long links can't be a choice value (100 chars); returning nothing keeps the typed text
            return [app_commands.Choice(name=f"Link: {query[:90]}", value=query)] if len(query) <= 100 else []

        now = time.monotonic()
        key = query.lower()
        cached = self._autocomplete_cache.get(key)
        if cached and (now - cached[0] < 600.0):
            songs = cached[1]
        else:
            session = await self._get_http_session()
            songs = saavn.dedupe(await saavn.search(session, query, limit=30, timeout=2.0))[:10]
            if songs:
                self._autocomplete_cache[key] = (now, songs)
                if len(self._autocomplete_cache) > 1000:
                    cutoff = now - 600.0
                    self._autocomplete_cache = {k: v for k, v in self._autocomplete_cache.items() if v[0] > cutoff}

        c_mode = "off"
        if interaction.guild_id:
            try:
                from utils.censor import get_cached_censor_mode
                c_mode = get_cached_censor_mode(interaction.guild_id)
            except Exception:
                pass

        choices: List[app_commands.Choice[str]] = []
        for s in songs:
            label = f"{s.title} · {', '.join(s.artists[:2]) or 'Unknown Artist'} · {format_duration(s.duration)}"
            if s.year:
                label += f" · {s.year}"
            if c_mode != "off":
                try:
                    from utils.censor import censor_text
                    label = censor_text(label, mode=c_mode)
                except Exception:
                    pass
            choices.append(app_commands.Choice(name=label[:100], value=s.link))
        return choices

    async def _voice_precheck(self, interaction: discord.Interaction) -> Optional[discord.VoiceChannel | discord.StageChannel]:
        """Checks the member's voice channel, /talk, permissions and the node. Sends the error itself."""
        # In a DM or a server Dexel isn't in, interaction.user is a plain User (no .voice) and there is no guild.
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            err = create_v2_card_view(title="Server Required", description="Music plays in a server voice channel, so I can't do it here. Add me to a server and use it there.")
            await interaction.followup.send(view=err, ephemeral=True)
            return None

        if not interaction.user.voice or not interaction.user.voice.channel:
            err = create_v2_card_view(title="Voice Channel Required", description="You must be connected to a voice channel.")
            await interaction.followup.send(view=err, ephemeral=True)
            return None

        talk_cog = self.bot.get_cog("Talk")
        if talk_cog and talk_cog.is_talking(interaction.guild_id):
            err = create_v2_card_view(title="Voice Busy", description="Someone is using `/talk` here. Music can play once it ends.")
            await interaction.followup.send(view=err, ephemeral=True)
            return None

        voice_channel = interaction.user.voice.channel
        can_connect, perm_err = await self._prepare_voice_channel(voice_channel, interaction.guild)
        if not can_connect:
            err = create_v2_card_view(
                title="Voice Permission Issue",
                description=perm_err or "Cannot join voice channel.",
            )
            await interaction.followup.send(view=err, ephemeral=True)
            return None

        connected = await self._ensure_node_connected()
        if not connected:
            err = create_v2_card_view(
                title="Music Service Unavailable",
                description="The music streaming cluster is currently reconnecting. Please try again in a few moments.",
            )
            await interaction.followup.send(view=err, ephemeral=True)
            return None
        return voice_channel

    async def _connect_player(
        self, interaction: discord.Interaction, voice_channel: Any, cfg: Dict[str, Any]
    ) -> Optional[DexelPlayer]:
        """Joins (or moves to) the voice channel. Sends the error itself."""
        conn_lock = self._get_connect_lock(interaction.guild_id)
        async with conn_lock:
            player = self.get_player(interaction.guild_id)
            if not player or not player.connected:
                try:
                    player = await voice_channel.connect(cls=DexelPlayer, self_deaf=True)
                    player.cog = self
                    player.stay_seconds = STAY_SECONDS
                    init_vol = cfg.get("volume", 100)
                    await player.set_volume(init_vol)
                    await self._handle_stage_channel(interaction.guild)
                except Exception as e:
                    err = create_v2_card_view(
                        title="Voice Connection Failed",
                        description=f"Could not connect to voice channel: `{e}`",
                    )
                    await interaction.followup.send(view=err, ephemeral=True)
                    return None
            elif player.channel != voice_channel:
                listeners = [m for m in getattr(player.channel, "members", []) if not m.bot]
                if listeners and (player.playing or player.current):
                    err = create_v2_card_view(
                        title="Music Is Playing Elsewhere",
                        description=f"I'm playing in {player.channel.mention} for others. Join that channel to use music.",
                    )
                    await interaction.followup.send(view=err, ephemeral=True)
                    return None
                try:
                    await player.move_to(voice_channel)
                    await self._handle_stage_channel(interaction.guild)
                except Exception as e:
                    err = create_v2_card_view(
                        title="Cannot Move Channel",
                        description=f"Failed to switch to {voice_channel.mention}: `{e}`",
                    )
                    await interaction.followup.send(view=err, ephemeral=True)
                    return None
        return player

    async def _post_booth(self, interaction: discord.Interaction, player: Optional[DexelPlayer]) -> None:
        """Sends the Music Booth as the interaction's reply and tracks it for live updates."""
        cfg = await self.get_config(interaction.guild_id)
        booth_view = MusicBoothView(self.bot, interaction.guild_id, player, cfg, self.votes(interaction.guild_id))
        booth_msg = await interaction.followup.send(view=booth_view, wait=True)
        if booth_msg:
            self._booth_messages[interaction.guild_id] = booth_msg
            self._booth_last_edit[interaction.guild_id] = time.monotonic()

    @app_commands.command(name="play", description="Stream music in your voice channel.")
    @app_commands.describe(query="Song name (pick from the list), or a JioSaavn, Spotify or YouTube song, playlist or album link")
    @app_commands.autocomplete(query=play_autocomplete)
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        await interaction.response.defer(thinking=True)
        if interaction.guild_id:
            try:
                from utils.censor import resolve_censor_mode
                await resolve_censor_mode(self.bot, interaction.guild_id)
            except Exception:
                pass
        cfg = await self.get_config(interaction.guild_id)

        voice_channel = await self._voice_precheck(interaction)
        if not voice_channel:
            return

        # Spotify and YouTube playlists/albums: match every song on JioSaavn, then queue them.
        link = importers.parse_link(query)
        if link and link.platform in ("spotify", "youtube"):
            try:
                source, rows, missed = await self._read_and_match(link, PLAY_ROWS_CAP, self._progress_editor(interaction))
            except importers.ImportFailed as e:
                err = create_v2_card_view(title="Couldn't Import", description=str(e))
                await interaction.edit_original_response(view=err)
                return
            if not rows:
                err = create_v2_card_view(title="No Matches", description=f"None of the songs in **{source.name}** were found on JioSaavn.")
                await interaction.edit_original_response(view=err)
                return
            note = f"Queued {len(rows)} of {len(source.songs)} songs from **{source.name}**."
            if missed:
                note += f" {len(missed)} weren't found on JioSaavn."
            if source.note:
                note += f" {source.note}"
            await self.play_rows(interaction, rows, source.name, booth_reply=True, note=note)
            return

        # Resolve before joining voice, so a failed search doesn't leave the bot sitting in the channel
        tracks, resolve_err = await self._resolve_query(query)
        if not tracks:
            err = create_v2_card_view(title="No Results", description=resolve_err or f"Nothing found for `{query[:80]}`.")
            await interaction.followup.send(view=err, ephemeral=True)
            return

        player = await self._connect_player(interaction, voice_channel, cfg)
        if not player:
            return

        if isinstance(tracks, wavelink.Playlist):
            if not tracks.tracks:
                err = create_v2_card_view(
                    title="Empty Playlist",
                    description=f"Playlist `{query[:80]}` contains no playable tracks or is private.",
                )
                await interaction.followup.send(view=err, ephemeral=True)
                return

            for t in tracks.tracks:
                t.extras = {"requester_id": interaction.user.id, "requester_name": interaction.user.display_name}
            if player.current is None:
                try:
                    await player.play(tracks.tracks[0], volume=player.volume)
                    for t in tracks.tracks[1:]:
                        await player.queue.put_wait(t)
                except Exception as e:
                    logger.warning(f"[Music] Play failed for guild {interaction.guild_id}: {e}")
                    err = create_v2_card_view(
                        title="Playback Error",
                        description=f"Failed to stream `{tracks.tracks[0].title[:50]}` from audio node. Please try again.",
                    )
                    await interaction.followup.send(view=err, ephemeral=True)
                    return
            else:
                for t in tracks.tracks:
                    await player.queue.put_wait(t)

        else:
            first_track: wavelink.Playable = tracks[0]
            first_track.extras = {"requester_id": interaction.user.id, "requester_name": interaction.user.display_name}
            if player.current is None:
                try:
                    await player.play(first_track, volume=player.volume)
                except Exception as e:
                    logger.warning(f"[Music] Play failed for guild {interaction.guild_id}: {e}")
                    err = create_v2_card_view(
                        title="Playback Error",
                        description=f"Failed to stream `{first_track.title[:50]}` from audio node. Please try again.",
                    )
                    await interaction.followup.send(view=err, ephemeral=True)
                    return
            else:
                await player.queue.put_wait(first_track)

        await self._post_booth(interaction, player)

    @app_commands.command(name="skip", description="Skip the current song, or vote to skip it.")
    @command_cooldown(1, 3.0)
    async def skip(self, interaction: discord.Interaction) -> None:
        member = interaction.user
        if not interaction.guild or not isinstance(member, discord.Member):
            err = create_v2_card_view(title="Server Only", description="Use this in a server.")
            await interaction.response.send_message(view=err, ephemeral=True)
            return
        player = self.get_player(interaction.guild.id)
        if not player or not player.current:
            err = create_v2_card_view(title="Nothing Playing", description="There is no song to skip.")
            await interaction.response.send_message(view=err, ephemeral=True)
            return
        if not member.voice or not player.channel or member.voice.channel != player.channel:
            where = f"<#{player.channel.id}>" if player.channel else "the bot's voice channel"
            err = create_v2_card_view(title="Wrong Voice Channel", description=f"Join {where} to skip.")
            await interaction.response.send_message(view=err, ephemeral=True)
            return

        title = Track.from_playable(player.current, guild_id=interaction.guild.id).title
        status, count, required = await self.request_skip(member)
        if status == "skipped":
            card = create_v2_card_view(title="Skipped", description=f"Skipped **{title}**.")
            await interaction.response.send_message(view=card)
        elif status == "voted":
            card = create_v2_card_view(
                title="Vote to Skip",
                description=f"**{member.display_name}** voted to skip **{title}**: {count}/{required}.",
            )
            await interaction.response.send_message(view=card)
        elif status == "already":
            card = create_v2_card_view(title="Already Voted", description=f"You already voted. {count}/{required} so far.")
            await interaction.response.send_message(view=card, ephemeral=True)
        else:
            err = create_v2_card_view(title="Nothing Playing", description="There is no song to skip.")
            await interaction.response.send_message(view=err, ephemeral=True)

    @music_group.command(name="booth", description="Spawn or update the interactive Music Booth controller card.")
    @require_bot_in_guild()
    @command_cooldown(1, 5.0)
    async def booth(self, interaction: discord.Interaction) -> None:
        """Spawn the interactive Music Booth card directly."""
        await interaction.response.defer()

        if not interaction.guild or not interaction.channel:
            err = create_v2_card_view(title="Error", description="This command must be used in a server channel.")
            await interaction.followup.send(view=err, ephemeral=True)
            return

        cfg = await self.get_config(interaction.guild_id)
        player = self.get_player(interaction.guild_id)
        votes = self.votes(interaction.guild_id)
        view = MusicBoothView(self.bot, interaction.guild_id, player, cfg, votes)

        try:
            msg = await interaction.followup.send(view=view)
            self._booth_messages[interaction.guild_id] = msg
        except Exception as e:
            err = create_v2_card_view(
                title="Error Spawning Music Booth",
                description=f"Could not spawn Music Booth: `{e}`",
            )
            await interaction.followup.send(view=err, ephemeral=True)

    @music_group.command(name="liked", description="See and play your liked songs.")
    @command_cooldown(1, 3.0)
    async def liked(self, interaction: discord.Interaction) -> None:
        db = await self._get_db()
        if not db:
            err = create_v2_card_view(title="Liked Songs Unavailable", description="Liked songs can't be loaded right now. Try again later.")
            await interaction.response.send_message(view=err, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        view = LikedSongsView(self.bot, interaction.user.id, interaction.guild_id)
        await view.refresh()
        await interaction.followup.send(view=view, ephemeral=True)

    async def play_liked(self, interaction: discord.Interaction, rows: List[Dict[str, Any]]) -> None:
        await self.play_rows(interaction, rows, "liked songs")

    async def play_rows(
        self,
        interaction: discord.Interaction,
        rows: List[Dict[str, Any]],
        label: str,
        *,
        booth_reply: bool = False,
        note: str = "",
    ) -> None:
        """Plays saved songs (liked, a playlist, history, an import). The interaction is already deferred.

        The first song that loads starts at once (or joins the queue); the rest load in the
        background. booth_reply=True posts the booth as the interaction's reply (used by /play).
        """
        if not interaction.guild:
            err = create_v2_card_view(title="Server Only", description="Play songs from a server's voice channel.")
            await interaction.followup.send(view=err, ephemeral=True)
            return
        voice_channel = await self._voice_precheck(interaction)
        if not voice_channel:
            return
        rows = [r for r in rows if r.get("uri")][:PLAY_ROWS_CAP]
        extras = {"requester_id": interaction.user.id, "requester_name": interaction.user.display_name}

        first, rest = None, list(rows)
        tries = 0
        while rest and first is None and tries < 5:
            tries += 1
            res = await self._load(rest.pop(0)["uri"])
            first = res[0] if isinstance(res, list) and res else None
        if first is None:
            err = create_v2_card_view(title="Couldn't Play", description="These songs couldn't be loaded right now. Try again in a minute.")
            await interaction.followup.send(view=err, ephemeral=True)
            return

        cfg = await self.get_config(interaction.guild_id)
        player = await self._connect_player(interaction, voice_channel, cfg)
        if not player:
            return
        first.extras = dict(extras)
        try:
            if player.current is None:
                await player.play(first, volume=player.volume)
            else:
                await player.queue.put_wait(first)
        except Exception as e:
            logger.warning(f"[Music] Saved-song playback failed in guild {interaction.guild_id}: {e}")
            err = create_v2_card_view(title="Playback Error", description=f"Couldn't stream **{first.title[:60]}**. Try again.")
            await interaction.followup.send(view=err, ephemeral=True)
            return

        if rest:
            self.bot.loop.create_task(self._queue_rows_rest(player, rest, extras))

        if booth_reply:
            booth = MusicBoothView(self.bot, interaction.guild_id, player, cfg, self.votes(interaction.guild_id))
            try:
                await interaction.edit_original_response(view=booth)
                self._booth_messages[interaction.guild_id] = await interaction.original_response()
                self._booth_last_edit[interaction.guild_id] = time.monotonic()
            except discord.HTTPException as e:
                logger.debug(f"[Music] Could not post booth in guild {interaction.guild_id}: {e}")
            if note:
                await interaction.followup.send(view=create_v2_card_view(title="Imported", description=note), ephemeral=True)
            return

        label = discord.utils.escape_markdown(label[:80])
        desc = f"Playing **{label}**: **{discord.utils.escape_markdown(first.title[:80])}**"
        desc += f" now, {len(rest)} more on the way." if rest else "."
        if note:
            desc += f"\n{note}"
        await interaction.followup.send(view=create_v2_card_view(title="Playing", description=desc), ephemeral=True)
        if interaction.guild_id in self._booth_messages:
            await self._update_music_booth(interaction.guild_id)
        elif interaction.channel is not None:
            try:
                view = MusicBoothView(self.bot, interaction.guild_id, player, cfg, self.votes(interaction.guild_id))
                self._booth_messages[interaction.guild_id] = await interaction.channel.send(view=view)
                self._booth_last_edit[interaction.guild_id] = time.monotonic()
            except discord.HTTPException as e:
                logger.debug(f"[Music] Could not post booth in guild {interaction.guild_id}: {e}")

    async def _queue_rows_rest(self, player: DexelPlayer, rows: List[Dict[str, Any]], extras: Dict[str, Any]) -> None:
        """Loads saved songs a few at a time and queues them in order. Stops if the session ends."""
        guild_id = player.guild.id if player.guild else 0
        for i in range(0, len(rows), LOAD_CHUNK):
            if not player.connected or self.get_player(guild_id) is not player:
                return
            chunk = rows[i:i + LOAD_CHUNK]
            results = await asyncio.gather(*(self._load(r["uri"]) for r in chunk))
            for res in results:
                track = res[0] if isinstance(res, list) and res else None
                if track is None:
                    continue
                track.extras = dict(extras)
                await player.queue.put_wait(track)
            if i == 0 and guild_id:
                await self._update_music_booth(guild_id)
        if guild_id:
            await self._update_music_booth(guild_id)

    _queue_liked_rest = _queue_rows_rest

    # --- Playlist imports (Spotify, YouTube, JioSaavn) ---

    def _progress_editor(self, interaction: discord.Interaction) -> "importers.ProgressFn":
        """Edits the deferred reply with matching progress, at most every few seconds."""
        last = [0.0]

        async def progress(done: int, total: int) -> None:
            now = time.monotonic()
            if done < total and now - last[0] < IMPORT_PROGRESS_EVERY:
                return
            last[0] = now
            card = create_v2_card_view(title="Importing", description=f"Finding songs on JioSaavn: {done} of {total}...")
            try:
                await interaction.edit_original_response(view=card)
            except discord.HTTPException:
                pass

        return progress

    async def _read_and_match(
        self, link: "importers.Link", limit: int, on_progress: Optional["importers.ProgressFn"] = None
    ) -> Tuple["importers.Source", List[Dict[str, Any]], List[str]]:
        """Reads a playlist/album link and finds its songs on JioSaavn.

        Returns (source, rows ready to save or play, labels of songs not found). Raises ImportFailed.
        """
        if link.platform == "jiosaavn":
            res = await self._load(link.url)
            if not isinstance(res, wavelink.Playlist) or not res.tracks:
                raise importers.ImportFailed("That JioSaavn playlist or album couldn't be loaded.")
            rows = [importers.playable_row(t) for t in res.tracks[:limit]]
            return importers.Source(name=str(res.name or "JioSaavn playlist")[:100], songs=[]), rows, []

        session = aiohttp.ClientSession(headers={"User-Agent": importers.BROWSER_UA})
        try:
            if link.platform == "spotify":
                source = await importers.read_spotify(session, link.kind, link.id)
            else:
                source = await importers.read_youtube(session, link.id, getattr(config, "YOUTUBE_API_KEY", ""), limit)
            songs = source.songs[:limit]
            if not songs:
                raise importers.ImportFailed(f"**{source.name}** has no songs.")
            if on_progress:
                await on_progress(0, len(songs))
            matches = await importers.match_all(session, songs, on_progress)
        finally:
            await session.close()

        rows, missed, seen = [], [], set()
        for song, match in zip(songs, matches):
            if not match:
                missed.append(song.label)
            elif match.id not in seen:
                seen.add(match.id)
                rows.append(importers.song_row(match))
        source.songs = songs
        logger.info(f"[Music] Imported {link.platform} {link.kind}: {len(rows)}/{len(songs)} matched")
        return source, rows, missed

    async def run_import(self, interaction: discord.Interaction, link_text: str, name: Optional[str], *, play: bool) -> None:
        """/playlist import: reads the link, matches songs and saves a new playlist. Already deferred."""
        from cogs.music.playlist_ui import ImportResultView, unique_name

        async def fail(title: str, text: str) -> None:
            await interaction.edit_original_response(view=create_v2_card_view(title=title, description=text))

        link = importers.parse_link(link_text)
        if not link:
            await fail("Not a Playlist Link", "Paste a Spotify, YouTube or JioSaavn playlist or album link.")
            return
        db = await self._get_db()
        if not db:
            await fail("Playlists Unavailable", "Playlists can't be saved right now. Try again later.")
            return
        user_id = interaction.user.id
        max_lists, max_songs = db.playlist_limits()
        if len(await db.list_playlists(user_id)) >= max_lists:
            await fail("Playlist Limit Reached", f"You have {max_lists} playlists, the most allowed. Delete one first.")
            return

        try:
            source, rows, missed = await self._read_and_match(link, max_songs, self._progress_editor(interaction))
        except importers.ImportFailed as e:
            await fail("Couldn't Import", str(e))
            return
        if not rows:
            await fail("No Matches", f"None of the songs in **{source.name}** were found on JioSaavn.")
            return

        pl_name = await unique_name(db, user_id, (name or "").strip() or source.name)
        playlist, err = await db.create_playlist(user_id, pl_name, source=link.platform)
        if not playlist:
            await fail("Couldn't Save", "You hit the playlist limit." if err == "limit" else "Pick a different name and try again.")
            return
        result = await db.add_playlist_songs(user_id, int(playlist["id"]), rows) or (0, 0, 0)
        added, _, over = result
        total = len(source.songs) or len(rows)
        summary = f"**{added} of {total} songs saved** from {link.platform_name}."
        if missed:
            summary += f" {len(missed)} weren't found on JioSaavn."
        if over:
            summary += f" {over} didn't fit ({max_songs:,} songs max)."
        if source.note:
            summary += f"\n-# {source.note}"
        playlist = await db.get_playlist(int(playlist["id"])) or playlist
        view = ImportResultView(self.bot, user_id, interaction.guild_id, playlist, summary, missed)
        await interaction.edit_original_response(view=view)
        if play:
            saved = await db.get_playlist_songs(int(playlist["id"]), 0, PLAY_ROWS_CAP)
            await self.play_rows(interaction, saved, playlist["name"])

    @music_group.command(name="history", description="See and replay the songs played recently in this server.")
    @command_cooldown(1, 3.0)
    async def history(self, interaction: discord.Interaction) -> None:
        from cogs.music.playlist_ui import HistoryView

        if not interaction.guild_id or not interaction.guild:
            err = create_v2_card_view(title="Server Only", description="Use this in a server.")
            await interaction.response.send_message(view=err, ephemeral=True)
            return
        db = await self._get_db()
        if not db:
            err = create_v2_card_view(title="History Unavailable", description="Try again later.")
            await interaction.response.send_message(view=err, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = await db.get_play_history(interaction.guild_id, 50)
        await interaction.followup.send(view=HistoryView(self.bot, interaction.user.id, interaction.guild_id, rows), ephemeral=True)

    @music_group.command(name="leaderboard", description="View server or global top music listeners and most played songs.")
    # @require_bot_in_guild()
    @command_cooldown(1, 5.0)
    @app_commands.describe(scope="Leaderboard scope: 'server' (current server) or 'discord' (global bot-wide)")
    async def leaderboard(
        self,
        interaction: discord.Interaction,
        scope: Literal["server", "discord"] = "server",
    ) -> None:
        """Browse the server or global music listening leaderboard."""
        await interaction.response.defer()

        db = await self._get_db()
        if not db:
            err = create_v2_card_view(title="Database Unavailable", description="Music leaderboard is temporarily unavailable.")
            await interaction.followup.send(view=err, ephemeral=True)
            return

        target_guild_id = interaction.guild_id if scope == "server" else None
        listeners_data = await db.get_guild_music_leaderboard(target_guild_id, limit=10)
        songs_data = await db.get_guild_top_songs(target_guild_id, limit=10)

        view = MusicLeaderboardView(
            bot=self.bot,
            guild=interaction.guild,
            listeners_data=listeners_data,
            songs_data=songs_data,
            view_mode="listeners",
            scope=scope,
            opener_id=interaction.user.id,
        )
        buf = await view.render_current_card()
        file = discord.File(buf, filename="music_leaderboard.png")
        await interaction.followup.send(file=file, view=view)

    @app_commands.command(name="queue", description="View and manage the upcoming music track queue.")
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def queue_cmd(self, interaction: discord.Interaction) -> None:
        """Browse the current music queue."""
        player = self.get_player(interaction.guild_id)
        view = QueueView(self.bot, interaction.guild_id, player, opener_id=interaction.user.id)
        await interaction.response.send_message(view=view, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    try:
        for node in list(wavelink.Pool.nodes.values()):
            await node.close(eject=True)
        await wavelink.Pool.close()
    except Exception:
        pass
    await bot.add_cog(Music(bot))
