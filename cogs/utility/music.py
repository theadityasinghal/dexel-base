import asyncio
import json
import logging
import math
import random
import time
import urllib.parse
from typing import Any, Dict, List, Literal, Optional, Set, Tuple, cast

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
import wavelink

from config import config
import hyperparams
from utils.db import DatabaseManager
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.ui import create_v2_card_view
from cogs.utility.music_ui import (
    MusicBoothView,
    DJBoothView,
    QueueView,
    MusicAudioControlsView,
    MusicLeaderboardView,
    Track,
    format_duration,
)

logger = logging.getLogger("dexel.music")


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
        self.loop_mode: str = "off"  # "off" | "queue"
        self.active_filter_name: str = "Normal"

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
        allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=False, private_channel=False),
        allowed_installs=app_commands.AppInstallationType(guild=True, user=False),
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._config_cache: Dict[int, Dict[str, Any]] = {}
        self._skip_votes: Dict[int, Set[int]] = {}
        self._booth_messages: Dict[int, discord.Message] = {}
        self._inactivity_tasks: Dict[int, asyncio.Task] = {}
        self._idle_disconnect_tasks: Dict[int, asyncio.Task] = {}
        self._booth_locks: Dict[int, asyncio.Lock] = {}
        self._connect_locks: Dict[int, asyncio.Lock] = {}
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._autocomplete_cache: Dict[str, Tuple[float, List[str]]] = {}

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
        """Connect to Lavalink v4 cluster on cog load."""
        if self.bot.user:
            await self._connect_nodes()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Ensure Wavelink pool is connected once the bot is ready."""
        if not wavelink.Pool.nodes:
            await self._connect_nodes()

    async def _connect_nodes(self) -> None:
        """Connects to healthy Lavalink v4 cluster nodes, supporting multiple redundant nodes."""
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
                nodes.append(
                    wavelink.Node(
                        identifier=ident,
                        uri=uri,
                        password=pw,
                        inactive_player_timeout=hyperparams.MUSIC_IDLE_DISCONNECT_SECONDS,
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
        """Guarantees at least one Lavalink node is in CONNECTED state before searching or playing."""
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
        for task in list(self._inactivity_tasks.values()) + list(self._idle_disconnect_tasks.values()):
            if not task.done():
                task.cancel()
        self._inactivity_tasks.clear()
        self._idle_disconnect_tasks.clear()

        if self._http_session and not self._http_session.closed:
            try:
                await self._http_session.close()
            except Exception:
                pass
        try:
            for node in list(wavelink.Pool.nodes.values()):
                await node.close(eject=True)
            await wavelink.Pool.close()
        except Exception:
            pass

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
        if hasattr(self.bot, "supabase_db") and self.bot.supabase_db:
            return DatabaseManager(self.bot.supabase_db)
        return None

    async def get_config(self, guild_id: int) -> Dict[str, Any]:
        if guild_id in self._config_cache and isinstance(self._config_cache[guild_id], dict):
            return self._config_cache[guild_id]

        default_cfg: Dict[str, Any] = {
            "guild_id": guild_id,
            "autoplay": False,
            "volume": hyperparams.MUSIC_DEFAULT_VOLUME,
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
                valid_keys = {"autoplay", "volume"}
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
        bot_member = guild.me or (guild.get_member(self.bot.user.id) if self.bot.user else None)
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
        bot_member = guild.me or (guild.get_member(self.bot.user.id) if self.bot.user else None)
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
        """Sets the voice channel status banner."""
        try:
            await channel.edit(status=status_text[:100])
        except Exception:
            pass

    async def _clear_voice_status(self, channel: discord.VoiceChannel | discord.StageChannel) -> None:
        """Clears the voice channel status banner."""
        try:
            await channel.edit(status=None)
        except Exception:
            pass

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
    async def on_wavelink_inactive_player(self, player: DexelPlayer) -> None:
        """Auto-disconnects player when Lavalink inactivity timeout is reached."""
        if player and player.guild:
            guild_id = player.guild.id
            logger.info(f"[Music] Inactivity player timeout reached for guild {guild_id}")
            if player.channel:
                await self._clear_voice_status(player.channel)
            if player.connected:
                await player.disconnect()
            await self._update_music_booth(guild_id)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """Prunes in-memory caches and background tasks when the bot leaves a guild."""
        guild_id = guild.id
        self._config_cache.pop(guild_id, None)
        self._skip_votes.pop(guild_id, None)
        self._booth_messages.pop(guild_id, None)
        self._booth_locks.pop(guild_id, None)
        self._connect_locks.pop(guild_id, None)
        task = self._inactivity_tasks.pop(guild_id, None)
        if task and not task.done():
            task.cancel()
        idle_task = self._idle_disconnect_tasks.pop(guild_id, None)
        if idle_task and not idle_task.done():
            idle_task.cancel()

    @commands.Cog.listener()
    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload) -> None:
        player: Optional[DexelPlayer] = cast(Optional[DexelPlayer], payload.player)
        track: wavelink.Playable = payload.track
        if not player or not player.guild:
            return

        guild_id = player.guild.id
        player.cog = self
        self._skip_votes.pop(guild_id, None)

        idle_task = self._idle_disconnect_tasks.pop(guild_id, None)
        if idle_task and not idle_task.done():
            idle_task.cancel()

        if player.guild:
            await self._handle_stage_channel(player.guild)

        if player.channel:
            await self._set_voice_status(player.channel, f"Playing: {track.title} • {track.author}"[:100])

        # Record music play and co-listeners in database
        db = await self._get_db()
        if db and player and player.channel:
            companion_ids = [m.id for m in player.channel.members if not m.bot]
            req_id = 0
            extras = getattr(track, "extras", None)
            if isinstance(extras, dict):
                req_id = extras.get("requester_id", 0)
            if req_id == 0 and companion_ids:
                req_id = companion_ids[0]
            duration_sec = int((getattr(track, "length", 0) or 0) // 1000)

            self.bot.loop.create_task(
                db.record_music_listen(
                    guild_id=guild_id,
                    user_id=req_id,
                    track_title=str(getattr(track, "title", "Unknown Track")),
                    track_author=str(getattr(track, "author", "Unknown Artist")),
                    track_uri=str(getattr(track, "uri", "")),
                    duration_seconds=duration_sec,
                    companion_ids=companion_ids,
                )
            )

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
        self._skip_votes.pop(guild_id, None)

        # Handle playback failure reasons: "loadFailed", "error"
        if payload.reason in ("loadFailed", "error"):
            logger.warning(f"[Music] Track '{getattr(track, 'title', 'Unknown')}' ended with error reason='{payload.reason}' in guild {guild_id}")

            # 1. Attempt automatic fallback retry for the failed track on alternative resilient CDNs (SoundCloud / Deezer / Spotify)
            retried = getattr(track, "_retried_fallback", False) if track else True
            if track and not retried:
                track._retried_fallback = True  # Prevent infinite loops
                search_term = f"{getattr(track, 'title', '')} {getattr(track, 'author', '')}".strip()
                if search_term:
                    try:
                        # Prioritize non-youtube sources to bypass YouTube rate-limiting
                        fallback_results = await self._search_tracks(search_term, preferred_source="non_youtube")
                        if not fallback_results:
                            fallback_results = await self._search_tracks(search_term, preferred_source="all")
                        if fallback_results:
                            fallback_track = fallback_results.tracks[0] if isinstance(fallback_results, wavelink.Playlist) else fallback_results[0]
                            if fallback_track and getattr(fallback_track, "uri", "") != getattr(track, "uri", ""):
                                fallback_track._retried_fallback = True
                                fallback_track.extras = getattr(track, "extras", None)
                                logger.info(f"[Music] Recovered failed track '{track.title}' -> streaming alternative: '{fallback_track.title}'")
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
                if player.channel:
                    await self._clear_voice_status(player.channel)
                t_name = getattr(track, "title", "Track")[:25]
                await self._update_music_booth(guild_id, transition_state=f"Track unavailable: {t_name}")
                if guild_id not in self._idle_disconnect_tasks or self._idle_disconnect_tasks[guild_id].done():
                    self._idle_disconnect_tasks[guild_id] = self.bot.loop.create_task(self._idle_disconnect_task(guild_id, player))
                return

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
            await player.play(next_track, volume=player.volume)
        else:
            cfg = await self.get_config(guild_id)
            if cfg.get("autoplay") and track:
                try:
                    search_query = f"{track.author} radio"
                    rec_tracks = await self._search_tracks(search_query, preferred_source="non_youtube")
                    if not rec_tracks:
                        search_query = f"{track.author} {track.title}"
                        rec_tracks = await self._search_tracks(search_query, preferred_source="non_youtube")
                    if not rec_tracks:
                        rec_tracks = await self._search_tracks(f"{track.author} radio", preferred_source="all")
                    if rec_tracks:
                        history_uris = {getattr(t, "uri", "") for t in player.history}
                        history_uris.add(getattr(track, "uri", ""))
                        rec_list = rec_tracks.tracks if isinstance(rec_tracks, wavelink.Playlist) else rec_tracks
                        candidate = None
                        for candidate_track in rec_list:
                            cand_uri = getattr(candidate_track, "uri", "")
                            if cand_uri and cand_uri not in history_uris:
                                candidate = candidate_track
                                break
                        if candidate:
                            bot_id = self.bot.user.id if self.bot.user else 0
                            candidate.extras = {"requester_id": bot_id, "requester_name": "Dexel Autoplay"}
                            await player.play(candidate, volume=player.volume)
                            await self._update_music_booth(guild_id, transition_state="Autoplaying next track...")
                            self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 1.5))
                            return
                except Exception as e:
                    logger.debug(f"Autoplay recommendation error in guild {guild_id}: {e}")

            if player.channel:
                await self._clear_voice_status(player.channel)

            if guild_id not in self._idle_disconnect_tasks or self._idle_disconnect_tasks[guild_id].done():
                self._idle_disconnect_tasks[guild_id] = self.bot.loop.create_task(self._idle_disconnect_task(guild_id, player))

        await self._update_music_booth(guild_id, transition_state="Ending session...")
        self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 1.5))

    async def _idle_disconnect_task(self, guild_id: int, player: DexelPlayer) -> None:
        """Disconnects player after idle silence when queue is empty."""
        try:
            await asyncio.sleep(hyperparams.MUSIC_IDLE_DISCONNECT_SECONDS)
            if player.connected and (player.queue.is_empty and not player.playing):
                if player.channel:
                    await self._clear_voice_status(player.channel)
                await player.disconnect()
                await self._update_music_booth(guild_id)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.debug(f"Idle disconnect error in guild {guild_id}: {e}")

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: wavelink.TrackExceptionEventPayload) -> None:
        player: Optional[DexelPlayer] = cast(Optional[DexelPlayer], payload.player)
        track: Optional[wavelink.Playable] = getattr(payload, "track", None)
        logger.warning(f"[Music] Track exception in guild {getattr(player, 'guild', None)}: {payload.exception}")
        if not player or not player.guild:
            return

        guild_id = player.guild.id
        self._skip_votes.pop(guild_id, None)

        # Attempt recovery if not retried
        if track and not getattr(track, "_retried_fallback", False):
            track._retried_fallback = True
            search_term = f"{getattr(track, 'title', '')} {getattr(track, 'author', '')}".strip()
            if search_term:
                try:
                    fallback_results = await self._search_tracks(search_term, preferred_source="non_youtube")
                    if not fallback_results:
                        fallback_results = await self._search_tracks(search_term, preferred_source="all")
                    if fallback_results:
                        fallback_track = fallback_results.tracks[0] if isinstance(fallback_results, wavelink.Playlist) else fallback_results[0]
                        if fallback_track and getattr(fallback_track, "uri", "") != getattr(track, "uri", ""):
                            fallback_track._retried_fallback = True
                            fallback_track.extras = getattr(track, "extras", None)
                            await player.play(fallback_track, volume=player.volume)
                            await self._update_music_booth(guild_id, transition_state="Recovering alternative stream...")
                            self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 1.5))
                            return
                except Exception as e:
                    logger.debug(f"[Music] Exception fallback recovery error: {e}")

        if not player.queue.is_empty:
            try:
                next_track = await player.queue.get_wait()
                await player.play(next_track, volume=player.volume)
                await self._update_music_booth(guild_id, transition_state="Skipping failed track...")
                self.bot.loop.create_task(self._schedule_shade_transition(guild_id, 1.5))
            except Exception as e:
                logger.debug(f"Failed to play next track after exception in {guild_id}: {e}")
        else:
            if player.channel:
                await self._clear_voice_status(player.channel)
            await self._update_music_booth(guild_id, transition_state="Audio stream error")

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: wavelink.TrackStuckEventPayload) -> None:
        player: Optional[DexelPlayer] = cast(Optional[DexelPlayer], payload.player)
        logger.warning(f"[Music] Track stuck in guild {getattr(player, 'guild', None)} (thresholdMs={payload.threshold})")
        if player and player.guild:
            guild_id = player.guild.id
            self._skip_votes.pop(guild_id, None)
            if not player.queue.is_empty:
                try:
                    next_track = await player.queue.get_wait()
                    await player.play(next_track, volume=player.volume)
                except Exception as e:
                    logger.debug(f"Failed to play next track after stuck in {guild_id}: {e}")
            else:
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
            votes = self._skip_votes.get(guild_id, set())

            if msg:
                try:
                    view = MusicBoothView(self.bot, guild_id, player, cfg, votes, transition_state=transition_state)
                    await msg.edit(view=view)
                    return
                except discord.NotFound:
                    self._booth_messages.pop(guild_id, None)
                except discord.HTTPException as e:
                    logger.debug(f"Transient error editing Music Booth in guild {guild_id}: {e}")
                    return

    # Alias for backward compatibility
    _update_dj_booth = _update_music_booth

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        """Handles auto-disconnect when listeners leave, and cleans up on bot disconnect or move."""
        guild = member.guild

        if self.bot.user and member.id == self.bot.user.id:
            if before.channel is not None and after.channel is None:
                self._skip_votes.pop(guild.id, None)
                task = self._inactivity_tasks.pop(guild.id, None)
                if task and not task.done():
                    task.cancel()
                idle_task = self._idle_disconnect_tasks.pop(guild.id, None)
                if idle_task and not idle_task.done():
                    idle_task.cancel()
                if before.channel:
                    await self._clear_voice_status(before.channel)
                player = self.get_player(guild.id)
                if player:
                    player.queue.clear()
                    player.history.clear()
                    player.loop_mode = "off"
                    player.active_filter_name = "Normal"
                await self._update_music_booth(guild.id)
            elif before.channel is not None and after.channel is not None and before.channel.id != after.channel.id:
                await self._clear_voice_status(before.channel)
                player = self.get_player(guild.id)
                if player and player.current:
                    track = Track.from_playable(player.current)
                    await self._set_voice_status(after.channel, f"Playing: {track.title} • {track.author}"[:100])
                if isinstance(after.channel, discord.StageChannel):
                    await self._handle_stage_channel(guild)
            elif after.channel is not None and isinstance(after.channel, discord.StageChannel):
                await self._handle_stage_channel(guild)
            return

        player = self.get_player(guild.id)
        if not player or not player.connected or not player.channel:
            return

        listeners = [m for m in player.channel.members if not m.bot and (not m.voice or (not m.voice.deaf and not m.voice.self_deaf))]
        if len(listeners) == 0:
            if guild.id not in self._inactivity_tasks or self._inactivity_tasks[guild.id].done():
                self._inactivity_tasks[guild.id] = self.bot.loop.create_task(self._auto_leave_task(guild.id, player))
        else:
            task = self._inactivity_tasks.pop(guild.id, None)
            if task and not task.done():
                task.cancel()

    async def _auto_leave_task(self, guild_id: int, player: DexelPlayer) -> None:
        try:
            await asyncio.sleep(90)
            if player.connected and player.channel:
                listeners = [m for m in player.channel.members if not m.bot and (not m.voice or (not m.voice.deaf and not m.voice.self_deaf))]
                if len(listeners) == 0:
                    if player.channel:
                        await self._clear_voice_status(player.channel)
                    await player.disconnect()
                    await self._update_music_booth(guild_id)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.debug(f"Auto-leave error in guild {guild_id}: {e}")

    async def _search_tracks(self, query: str, preferred_source: Literal["all", "non_youtube", "soundcloud", "youtube"] = "all") -> Any:
        """Searches tracks via Wavelink across SoundCloud, Spotify, Deezer, YouTube Music, YouTube, and direct URLs."""
        clean_query = query.strip()
        t0 = time.perf_counter()
        await self._ensure_node_connected()

        # 1. Direct URLs (YouTube, Spotify, SoundCloud, Deezer, Apple Music, etc.)
        if clean_query.startswith("http://") or clean_query.startswith("https://"):
            try:
                tracks = await wavelink.Playable.search(clean_query)
                if tracks:
                    dur_ms = (time.perf_counter() - t0) * 1000
                    logger.debug(f"[Music] Direct URL search '{clean_query[:50]}' completed in {dur_ms:.1f}ms")
                    return tracks
            except Exception as e:
                logger.debug(f"[Music] Direct URL track search error for '{clean_query}': {e}")

        # Prepare variations of search terms (clean up hyphens, artist/title order, etc.)
        terms = [clean_query]
        if " - " in clean_query:
            parts = clean_query.split(" - ", 1)
            t_title = parts[0].split("(")[0].split("[")[0].strip()
            t_artist = parts[1].split("&")[0].split(",")[0].split("(")[0].strip()
            terms.append(f"{t_title} {t_artist}")
            terms.append(f"{t_artist} {t_title}")
        elif " by " in clean_query:
            parts = clean_query.split(" by ", 1)
            t_title = parts[0].strip()
            t_artist = parts[1].strip()
            terms.append(f"{t_title} {t_artist}")

        # Determine search strategy based on preferred_source
        if preferred_source == "non_youtube":
            search_sources = [wavelink.TrackSource.SoundCloud]
            search_prefixes = ("scsearch:", "dzsearch:", "spsearch:")
        elif preferred_source == "soundcloud":
            search_sources = [wavelink.TrackSource.SoundCloud]
            search_prefixes = ("scsearch:",)
        elif preferred_source == "youtube":
            search_sources = [wavelink.TrackSource.YouTubeMusic, wavelink.TrackSource.YouTube]
            search_prefixes = ("ytmsearch:", "ytsearch:")
        else:
            # Resilient default: SoundCloud -> YouTube Music -> YouTube -> Deezer -> Spotify
            search_sources = [
                wavelink.TrackSource.SoundCloud,
                wavelink.TrackSource.YouTubeMusic,
                wavelink.TrackSource.YouTube,
            ]
            search_prefixes = ("scsearch:", "dzsearch:", "spsearch:", "ytmsearch:", "ytsearch:")

        # Try wavelink TrackSources
        for source in search_sources:
            for term in terms:
                try:
                    tracks = await wavelink.Playable.search(term, source=source)
                    if tracks:
                        dur_ms = (time.perf_counter() - t0) * 1000
                        logger.debug(f"[Music] Search '{term[:50]}' via {source} succeeded in {dur_ms:.1f}ms")
                        return tracks
                except Exception as e:
                    logger.debug(f"[Music] Track search error for '{term}' via {source}: {e}")

        # Raw search prefix fallbacks
        for prefix in search_prefixes:
            for term in terms:
                try:
                    tracks = await wavelink.Playable.search(f"{prefix}{term}")
                    if tracks:
                        dur_ms = (time.perf_counter() - t0) * 1000
                        logger.debug(f"[Music] Prefix search '{prefix}{term[:40]}' succeeded in {dur_ms:.1f}ms")
                        return tracks
                except Exception:
                    pass

        return None

    async def play_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        """Instant high-precision song autocomplete with track titles, artists, and durations."""
        query = (current or "").strip()
        if not query:
            return []

        if query.startswith("http://") or query.startswith("https://"):
            return [app_commands.Choice(name=f"Direct Link: {query[:75]}", value=query[:100])]

        if len(query) < 2:
            return [app_commands.Choice(name=f"Search for '{query}'", value=query[:100])]

        now = time.monotonic()
        cached = self._autocomplete_cache.get(query.lower())
        if cached and (now - cached[0] < 600.0):
            return cached[1]

        choices = [app_commands.Choice(name=f"Search for '{query[:75]}'", value=query[:100])]
        session = await self._get_http_session()

        try:
            url = f"https://itunes.apple.com/search?term={urllib.parse.quote(query)}&media=music&entity=song&limit=5"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=0.7)) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    seen_titles = set()
                    for item in data.get("results", []):
                        title = str(item.get("trackName", "")).strip()
                        artist = str(item.get("artistName", "")).strip()
                        if not title:
                            continue

                        dedup_key = f"{title.lower()}:{artist.lower()}"
                        if dedup_key in seen_titles:
                            continue
                        seen_titles.add(dedup_key)

                        millis = item.get("trackTimeMillis", 0)
                        sec = millis // 1000
                        m, s = divmod(sec, 60)
                        dur_str = f" ({m}:{s:02d})" if millis > 0 else ""

                        clean_title_str = title.replace("[", "(").replace("]", ")")
                        clean_artist_str = artist.replace("[", "(").replace("]", ")")

                        label = f"{clean_title_str} by {clean_artist_str}{dur_str}"[:100]
                        value = f"{clean_title_str} {clean_artist_str}"[:100]
                        choices.append(app_commands.Choice(name=label, value=value))

                        if len(choices) >= 6:
                            break
        except Exception:
            pass

        if len(choices) <= 1:
            try:
                yt_url = f"https://suggestqueries.google.com/complete/search?client=firefox&ds=yt&q={urllib.parse.quote(query)}"
                async with session.get(yt_url, timeout=aiohttp.ClientTimeout(total=0.4)) as resp:
                    if resp.status == 200:
                        yt_data = await resp.json(content_type=None)
                        suggestions = yt_data[1] if isinstance(yt_data, list) and len(yt_data) > 1 else []
                        for s in suggestions:
                            s_str = str(s).strip()
                            if s_str and s_str.lower() != query.lower():
                                clean_s = s_str.replace("[", "(").replace("]", ")")
                                choices.append(app_commands.Choice(name=f"{clean_s[:90]}", value=clean_s[:100]))
                            if len(choices) >= 6:
                                break
            except Exception:
                pass

        self._autocomplete_cache[query.lower()] = (now, choices[:6])
        if len(self._autocomplete_cache) > 1000:
            cutoff = now - 600.0
            self._autocomplete_cache = {k: v for k, v in self._autocomplete_cache.items() if v[0] > cutoff}

        return choices[:6]

    @app_commands.command(name="play", description="Stream music in your voice channel.")
    @app_commands.describe(query="Song title, artist, YouTube, Spotify, or SoundCloud link")
    @app_commands.autocomplete(query=play_autocomplete)
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        await interaction.response.defer(thinking=True)
        cfg = await self.get_config(interaction.guild_id)

        if not interaction.user.voice or not interaction.user.voice.channel:
            err = create_v2_card_view(title="Voice Channel Required", description="You must be connected to a voice channel.")
            await interaction.followup.send(view=err, ephemeral=True)
            return

        voice_channel = interaction.user.voice.channel
        can_connect, perm_err = await self._prepare_voice_channel(voice_channel, interaction.guild)
        if not can_connect:
            err = create_v2_card_view(
                title="Voice Permission Issue",
                description=perm_err or "Cannot join voice channel.",
            )
            await interaction.followup.send(view=err, ephemeral=True)
            return

        connected = await self._ensure_node_connected()
        if not connected:
            err = create_v2_card_view(
                title="Music Service Unavailable",
                description="The music streaming cluster is currently reconnecting. Please try again in a few moments.",
            )
            await interaction.followup.send(view=err, ephemeral=True)
            return

        conn_lock = self._get_connect_lock(interaction.guild_id)
        async with conn_lock:
            player = self.get_player(interaction.guild_id)
            if not player or not player.connected:
                try:
                    player = await voice_channel.connect(cls=DexelPlayer, self_deaf=True)
                    player.cog = self
                    init_vol = cfg.get("volume", hyperparams.MUSIC_DEFAULT_VOLUME)
                    await player.set_volume(init_vol)
                    await self._handle_stage_channel(interaction.guild)
                except Exception as e:
                    err = create_v2_card_view(
                        title="Voice Connection Failed",
                        description=f"Could not connect to voice channel: `{e}`",
                    )
                    await interaction.followup.send(view=err, ephemeral=True)
                    return
            elif player.channel != voice_channel:
                try:
                    await player.move_to(voice_channel)
                    await self._handle_stage_channel(interaction.guild)
                except Exception as e:
                    err = create_v2_card_view(
                        title="Cannot Move Channel",
                        description=f"Failed to switch to {voice_channel.mention}: `{e}`",
                    )
                    await interaction.followup.send(view=err, ephemeral=True)
                    return

        tracks = await self._search_tracks(query)
        if not tracks:
            err = create_v2_card_view(title="No Results", description=f"No matching tracks found for `{query[:80]}`.")
            await interaction.followup.send(view=err, ephemeral=True)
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
                await player.play(tracks.tracks[0], volume=player.volume)
                for t in tracks.tracks[1:]:
                    await player.queue.put_wait(t)
            else:
                for t in tracks.tracks:
                    await player.queue.put_wait(t)

        else:
            first_track: wavelink.Playable = tracks[0]
            first_track.extras = {"requester_id": interaction.user.id, "requester_name": interaction.user.display_name}
            if player.current is None:
                await player.play(first_track, volume=player.volume)
            else:
                await player.queue.put_wait(first_track)

        # Directly send the interactive Music Booth card as response
        votes = self._skip_votes.get(interaction.guild_id, set())
        booth_view = MusicBoothView(self.bot, interaction.guild_id, player, cfg, votes)
        booth_msg = await interaction.followup.send(view=booth_view)
        if booth_msg:
            self._booth_messages[interaction.guild_id] = booth_msg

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
        votes = self._skip_votes.get(interaction.guild_id, set())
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

    @music_group.command(name="leaderboard", description="View server or global top music listeners and most played songs.")
    @require_bot_in_guild()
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
    await bot.add_cog(Music(bot))
