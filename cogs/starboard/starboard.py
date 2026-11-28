import asyncio
import io
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands

from utils.command_gate import CommandGate
from utils.decorators import require_bot_in_guild
from utils.permissions import check as perm_check
from utils.image_generator import ImageGenerator, LeaderboardEntry
from utils.rate_limiter import command_cooldown
from utils.ui import (
    COLOR_DEFAULT,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    ModernV2LayoutView,
    create_v2_card_view,
)
from cogs.starboard.starboard_ui import StarboardSetupPanel
from utils.modules.panel import send_result
from utils.members import resolve_member

logger = logging.getLogger("dexel.starboard")

MEDAL_EMOJIS = ["🥇", "🥈", "🥉"]


class StarboardLeaderboardView(ModernV2LayoutView):
    """Components V2 view for Starboard engagement leaderboards with rendered image cards."""

    def __init__(
        self,
        bot: commands.Bot,
        guild: discord.Guild,
        author_id: int,
        top_members: List[Dict[str, Any]],
        top_messages: List[Dict[str, Any]],
        stats: Dict[str, Any],
        view_mode: str = "members",
    ):
        super().__init__(timeout=600.0)
        self.bot = bot
        self.guild = guild
        self.author_id = author_id
        self.top_members = top_members
        self.top_messages = top_messages
        self.stats = stats
        self.view_mode = view_mode
        self.image_gen = ImageGenerator()
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container()

        # Image Card MediaGallery
        container.add_item(
            discord.ui.MediaGallery(
                discord.MediaGalleryItem("attachment://starboard_leaderboard.png")
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        # Dropdown View Mode Switcher
        select_row = discord.ui.ActionRow()
        select_menu = discord.ui.Select(
            placeholder="Switch Leaderboard View...",
            options=[
                discord.SelectOption(
                    label="Top Starred Members",
                    value="members",
                    description="Members with the most star reactions received",
                    emoji="⭐",
                    default=(self.view_mode == "members"),
                ),
                discord.SelectOption(
                    label="Most Starred Messages",
                    value="messages",
                    description="Top highlighted viral posts in this server",
                    emoji="🏆",
                    default=(self.view_mode == "messages"),
                ),
            ],
            custom_id="starboard_lb_mode",
        )
        select_menu.callback = self._on_mode_change
        select_row.add_item(select_menu)
        container.add_item(select_row)

        self.add_item(container)

    async def render_current_card(self) -> io.BytesIO:
        async def fetch_avatar_and_name(uid: int) -> Tuple[Optional[bytes], str]:
            member = None
            if self.guild:
                try:
                    member = await asyncio.wait_for(resolve_member(self.guild, uid), timeout=2.0)
                except Exception:
                    member = None
            user = member or self.bot.get_user(uid)
            if not user:
                try:
                    user = await asyncio.wait_for(self.bot.fetch_user(uid), timeout=2.0)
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

        if self.view_mode == "members":
            max_stars = max(1, self.top_members[0]["total_stars"]) if self.top_members and self.top_members[0].get("total_stars", 0) > 0 else 1
            user_info = await asyncio.gather(*[fetch_avatar_and_name(row["author_id"]) for row in self.top_members])

            entries: List[LeaderboardEntry] = []
            for rank, (row, (av_bytes, name)) in enumerate(zip(self.top_members, user_info), start=1):
                stars = row["total_stars"]
                msgs = row["starred_messages"]
                progress = min(1.0, max(0.0, stars / max_stars)) if max_stars > 0 else 0.0

                entries.append(
                    LeaderboardEntry(
                        rank=rank,
                        name=name,
                        avatar_bytes=av_bytes,
                        primary_metric=f"⭐ {stars:,} stars",
                        secondary_metric=f"{msgs} message(s)",
                        progress=progress,
                        is_caller=(row["author_id"] == self.author_id),
                    )
                )

            caller_rank_idx = None
            for idx, r in enumerate(self.top_members, start=1):
                if r["author_id"] == self.author_id:
                    caller_rank_idx = idx
                    break
            caller_str = f"Your Position: #{caller_rank_idx} on Top Authors" if caller_rank_idx else "Your Position: Unranked"

            return await self.image_gen.generate_leaderboard_card(
                title=f"{self.guild.name}",
                subtitle="Starboard Top Starred Members",
                entries=entries,
                badge_text="TOP AUTHORS",
                caller_rank_text=caller_str,
                guild_name=self.guild.name,
                accent_color="#FFD700",
            )
        else:
            max_stars = max(1, self.top_messages[0]["star_count"]) if self.top_messages and self.top_messages[0].get("star_count", 0) > 0 else 1
            user_info = await asyncio.gather(*[fetch_avatar_and_name(row["author_id"]) for row in self.top_messages])

            entries: List[LeaderboardEntry] = []
            for rank, (row, (av_bytes, name)) in enumerate(zip(self.top_messages, user_info), start=1):
                stars = row["star_count"]
                progress = min(1.0, max(0.0, stars / max_stars)) if max_stars > 0 else 0.0

                entries.append(
                    LeaderboardEntry(
                        rank=rank,
                        name=name,
                        avatar_bytes=av_bytes,
                        primary_metric=f"⭐ {stars:,} stars",
                        secondary_metric=f"Message ID: {row['message_id']}",
                        progress=progress,
                        is_caller=(row["author_id"] == self.author_id),
                    )
                )

            return await self.image_gen.generate_leaderboard_card(
                title=f"{self.guild.name}",
                subtitle="Starboard Top Viral Messages",
                entries=entries,
                badge_text="VIRAL POSTS",
                caller_rank_text=f"Total Stars in Server: {self.stats.get('total_stars', 0):,}",
                guild_name=self.guild.name,
                accent_color="#FFD700",
            )

    async def _on_mode_change(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("You cannot control this leaderboard view.", ephemeral=True)
            return
        values = interaction.data.get("values", [])
        if values and values[0] != self.view_mode:
            self.view_mode = values[0]
            await interaction.response.defer()
            self._build_layout()
            buf = await self.render_current_card()
            file = discord.File(buf, filename="starboard_leaderboard.png")
            await interaction.edit_original_response(attachments=[file], view=self)
        else:
            await interaction.response.defer()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This leaderboard view is for the command caller.", ephemeral=True)
            return False
        return True


@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.allowed_installs(guilds=True, users=True)
class Starboard(commands.GroupCog, name="starboard", description="Dexel Starboard & Community Highlights"):
    """
    Advanced Starboard Cog for Dexel.
    Archives threshold-crossing messages to a dedicated channel as live-updating embeds
    and exposes a Components V2 Control Center plus engagement leaderboards.
    """

    CONFIG_CACHE_TTL = 30.0

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._config_cache: Dict[int, Tuple[Dict[str, Any], float]] = {}
        self._locks: Dict[int, asyncio.Lock] = {}

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    def _get_lock(self, message_id: int) -> asyncio.Lock:
        if message_id not in self._locks:
            self._locks[message_id] = asyncio.Lock()
        return self._locks[message_id]

    async def _get_or_fetch_channel(self, channel_id: int) -> Optional[discord.abc.GuildChannel]:
        """Fetch channel from memory cache or Discord REST with timeout."""
        if not channel_id:
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await asyncio.wait_for(self.bot.fetch_channel(channel_id), timeout=6.0)
            except Exception:
                return None
        return channel

    def _emoji_matches(self, emoji: Any, star_emoji: str) -> bool:
        """Robust emoji matcher supporting unicode, partial emojis, custom IDs, and animated formats."""
        if not emoji or not star_emoji:
            return False
        star_emoji = star_emoji.strip()
        if str(emoji) == star_emoji:
            return True
        emoji_id = getattr(emoji, "id", None)
        if emoji_id is not None:
            if str(emoji_id) in star_emoji:
                return True
        emoji_name = getattr(emoji, "name", None)
        if emoji_name is not None and emoji_name == star_emoji:
            return True
        return False

    # =========================================================================
    # 1. CONFIG CACHE
    # =========================================================================

    def invalidate_config_cache(self, guild_id: int) -> None:
        self._config_cache.pop(guild_id, None)
        if getattr(self.bot, "guild_registry", None):
            self.bot.guild_registry.invalidate(guild_id)
        try:
            from utils.config_cache import ConfigCacheManager
            ConfigCacheManager.invalidate_guild(self.bot, guild_id, "starboard")
        except Exception:
            pass

    async def _get_config(self, guild_id: int) -> Optional[Dict[str, Any]]:
        cached = self._config_cache.get(guild_id)
        now = time.monotonic()
        if cached and (now - cached[1]) < self.CONFIG_CACHE_TTL:
            return cached[0]

        db = await self._get_db()
        if not db:
            return None

        cfg = await db.get_module_config("starboard", guild_id)
        self._config_cache[guild_id] = (cfg, now)
        return cfg

    # =========================================================================
    # 2. REACTION ENGINE & LISTENERS
    # =========================================================================

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self._handle_reaction(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        await self._handle_reaction(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_clear_emoji(self, payload: discord.RawReactionClearEmojiEvent) -> None:
        await self._handle_clear(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent) -> None:
        await self._handle_clear(payload)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if not payload.guild_id:
            return
        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(payload.guild_id, "starboard"):
                return
        await self._handle_message_delete(payload.message_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        if not payload.guild_id:
            return
        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(payload.guild_id, "starboard"):
                return
        for mid in payload.message_ids:
            await self._handle_message_delete(mid)

    async def _handle_message_delete(self, message_id: int) -> None:
        """Clean up or update starboard mappings when an original message is deleted."""
        try:
            db = await self._get_db()
            if not db:
                return
            entry = await db.get_starboard_entry(message_id)
            if entry:
                await db.delete_starboard_entry(message_id)
        except Exception as e:
            logger.debug(f"Error handling message delete for starboard message {message_id}: {e}")

    async def _handle_reaction(self, payload: discord.RawReactionActionEvent) -> None:
        """Filter and dispatch a single reaction add/remove event."""
        if payload.guild_id is None or (self.bot.user and payload.user_id == self.bot.user.id):
            return

        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(payload.guild_id, "starboard"):
                return

        cfg = await self._get_config(payload.guild_id)
        if not cfg or not cfg.get("enabled") or not cfg.get("channel_id"):
            return

        # Never star the starboard itself, ignored channels, or non-matching emojis
        if payload.channel_id == cfg["channel_id"]:
            return
        if payload.channel_id in cfg.get("ignore_channels", []):
            return
        if not self._emoji_matches(payload.emoji, cfg.get("star_emoji", "⭐")):
            return

        await self._process_message(payload.guild_id, payload.channel_id, payload.message_id, cfg)

    async def _handle_clear(self, payload: Any) -> None:
        """Reaction clears drop the live count to zero for tracked messages."""
        if payload.guild_id is None:
            return

        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(payload.guild_id, "starboard"):
                return

        cfg = await self._get_config(payload.guild_id)
        if not cfg or not cfg.get("enabled") or not cfg.get("channel_id"):
            return

        emoji = getattr(payload, "emoji", None)
        if emoji is not None and not self._emoji_matches(emoji, cfg.get("star_emoji", "⭐")):
            return

        await self._process_message(payload.guild_id, payload.channel_id, payload.message_id, cfg)

    async def _process_message(self, guild_id: int, channel_id: int, message_id: int, cfg: Dict[str, Any]) -> None:
        """Core state machine: acquire per-message lock, count stars, post on threshold crossing, sync embeds."""
        lock = self._get_lock(message_id)
        async with lock:
            try:
                db = await self._get_db()
                if not db:
                    return

                try:
                    from utils.censor import resolve_censor_mode
                    await resolve_censor_mode(self.bot, guild_id)
                except Exception:
                    pass

                channel = await self._get_or_fetch_channel(channel_id)
                if channel is None:
                    return

                try:
                    message = await asyncio.wait_for(channel.fetch_message(message_id), timeout=8.0)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException, asyncio.TimeoutError):
                    # Original message deleted or inaccessible — embed snapshot stands
                    return

                if message.author.bot and not cfg.get("allow_bots", False):
                    return

                # NSFW Isolation Guard: Do not post NSFW source messages into SFW starboard channels
                source_is_nsfw = getattr(channel, "is_nsfw", lambda: False)() if callable(getattr(channel, "is_nsfw", None)) else getattr(channel, "nsfw", False)
                sb_channel = await self._get_or_fetch_channel(cfg["channel_id"])
                if sb_channel is not None:
                    sb_is_nsfw = getattr(sb_channel, "is_nsfw", lambda: False)() if callable(getattr(sb_channel, "is_nsfw", None)) else getattr(sb_channel, "nsfw", False)
                    if source_is_nsfw and not sb_is_nsfw:
                        logger.debug(f"Skipping starboard entry for message {message_id}: source is NSFW and starboard is SFW.")
                        return
                    # Privacy guard: never copy a message from a channel @everyone can't see into one they can.
                    everyone = getattr(getattr(channel, "guild", None), "default_role", None)
                    if everyone is not None and hasattr(channel, "permissions_for") and hasattr(sb_channel, "permissions_for"):
                        if sb_channel.permissions_for(everyone).view_channel and not channel.permissions_for(everyone).view_channel:
                            logger.debug(f"Skipping starboard entry for message {message_id}: source channel is private.")
                            return

                count = await self._count_stars(message, cfg)
                entry = await db.get_starboard_entry(message_id)

                if entry:
                    if count != entry["star_count"]:
                        await db.update_starboard_count(message_id, count)
                        await self._sync_starboard_post(db, entry, message, count, cfg)
                elif count >= cfg.get("threshold", 3):
                    await self._post_starboard_entry(db, message, count, cfg)
            except Exception:
                logger.exception(f"Error processing starboard reaction for message {message_id}")
        # Outside the lock: drop the entry unless another reaction is already waiting on it.
        if not lock.locked() and not getattr(lock, "_waiters", None):
            self._locks.pop(message_id, None)

    async def _count_stars(self, message: discord.Message, cfg: Dict[str, Any]) -> int:
        """Count qualifying reactors (bots excluded, optional self-star exclusion)."""
        star_emoji = cfg.get("star_emoji", "⭐")
        reaction = None
        for r in message.reactions:
            if self._emoji_matches(r.emoji, star_emoji):
                reaction = r
                break
        if reaction is None:
            return 0

        allow_self = cfg.get("allow_self_star", True)
        count = 0
        try:
            async for user in reaction.users(limit=500):
                if user.bot:
                    continue
                if not allow_self and user.id == message.author.id:
                    continue
                count += 1
        except discord.HTTPException:
            # Fallback to reaction count if reactor list pagination fails
            count = max(0, reaction.count - (1 if not allow_self else 0))
        return count

    async def _sync_starboard_post(
        self,
        db: Any,
        entry: Dict[str, Any],
        message: discord.Message,
        count: int,
        cfg: Dict[str, Any],
    ) -> None:
        """Edit the live starboard embed; repost if it was deleted and still qualifies."""
        sb_channel_id = entry.get("starboard_channel_id") or cfg.get("channel_id")
        sb_message_id = entry.get("starboard_message_id")
        if not sb_channel_id or not sb_message_id:
            return

        channel = await self._get_or_fetch_channel(sb_channel_id)
        if channel is None or not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            return

        try:
            sb_message = await asyncio.wait_for(channel.fetch_message(sb_message_id), timeout=8.0)
            await asyncio.wait_for(sb_message.edit(embed=self._build_embed(message, count, cfg)), timeout=8.0)
        except discord.NotFound:
            # Starboard post was removed — repost if the message still qualifies
            if count >= cfg.get("threshold", 3):
                await self._post_starboard_entry(db, message, count, cfg)
            else:
                await db.delete_starboard_entry(message.id)
        except (discord.Forbidden, discord.HTTPException, asyncio.TimeoutError):
            pass

    async def _post_starboard_entry(self, db: Any, message: discord.Message, count: int, cfg: Dict[str, Any]) -> None:
        """Post a fresh starboard embed and persist the message mapping."""
        channel = await self._get_or_fetch_channel(cfg["channel_id"])
        if channel is None or not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            logger.info(f"[Starboard] Channel {cfg['channel_id']} in guild {cfg['guild_id']} deleted or inaccessible. Clearing starboard channel.")
            self.invalidate_config_cache(cfg["guild_id"])
            await db.update_module_config("starboard", cfg["guild_id"], channel_id=None)
            return

        perms = channel.permissions_for(channel.guild.me)
        if not (perms.send_messages and perms.embed_links and perms.view_channel):
            logger.info(f"[Starboard] Lacking permissions (send/embed/view) in starboard channel {channel.id} in guild {cfg['guild_id']}. Clearing.")
            self.invalidate_config_cache(cfg["guild_id"])
            await db.update_module_config("starboard", cfg["guild_id"], channel_id=None)
            return

        # Double check if an entry was created in a race window
        existing = await db.get_starboard_entry(message.id)
        if existing and existing.get("starboard_message_id"):
            await self._sync_starboard_post(db, existing, message, count, cfg)
            return

        try:
            sb_message = await asyncio.wait_for(
                channel.send(embed=self._build_embed(message, count, cfg)),
                timeout=8.0,
            )
        except (discord.NotFound, discord.Forbidden) as e:
            logger.warning(f"[Starboard] Failed to post starboard embed in channel {channel.id} (404/403: {e}). Clearing starboard channel.")
            self.invalidate_config_cache(cfg["guild_id"])
            await db.update_module_config("starboard", cfg["guild_id"], channel_id=None)
            return
        except (discord.HTTPException, asyncio.TimeoutError):
            logger.warning(f"Failed to post starboard embed for message {message.id}")
            return

        try:
            await db.upsert_starboard_entry(
                guild_id=cfg["guild_id"],
                channel_id=message.channel.id,
                message_id=message.id,
                author_id=message.author.id,
                starboard_channel_id=sb_message.channel.id,
                starboard_message_id=sb_message.id,
                star_count=count,
            )
        except Exception as db_err:
            logger.error(f"Failed to record starboard entry in database for message {message.id}: {db_err}")

    def _build_embed(self, message: discord.Message, count: int, cfg: Dict[str, Any]) -> discord.Embed:
        """Classic starboard embed: author block, sanitized content snapshot, image, jump link."""
        star_emoji = cfg.get("star_emoji", "⭐")
        author = message.author
        channel_name = getattr(message.channel, "name", "unknown")

        embed = discord.Embed(
            title=f"{star_emoji} {count} • #{channel_name}"[:256],
            color=COLOR_DEFAULT,
        )
        author_name = str(author.display_name)[:256]
        guild_id = message.guild.id if message.guild else None
        if guild_id:
            try:
                from utils.censor import get_cached_censor_mode, censor_text
                c_mode = get_cached_censor_mode(guild_id)
                if c_mode != "off":
                    author_name = censor_text(author_name, mode=c_mode)
            except Exception:
                pass

        embed.set_author(
            name=author_name,
            icon_url=author.display_avatar.url,
        )

        content = (message.content or "").strip()
        if content:
            if guild_id:
                try:
                    from utils.censor import get_cached_censor_mode, censor_text
                    c_mode = get_cached_censor_mode(guild_id)
                    if c_mode != "off":
                        content = censor_text(content, mode=c_mode)
                except Exception:
                    pass

            if len(content) > 1000:
                content = content[:1000] + "..."
                # Prevent unclosed spoiler unmasking
                if content.count("||") % 2 != 0:
                    content += "||"
        else:
            content = "*[No text content]*"

        image_url: Optional[str] = None
        extra_attachments: List[discord.Attachment] = []
        for attachment in message.attachments:
            if (
                attachment.content_type
                and attachment.content_type.startswith("image/")
                and not attachment.is_spoiler()
                and image_url is None
            ):
                image_url = attachment.url
            else:
                extra_attachments.append(attachment)

        if image_url is None:
            for e in message.embeds:
                if e.image and e.image.url:
                    image_url = e.image.url
                    break
                if e.thumbnail and e.thumbnail.url:
                    image_url = e.thumbnail.url
                    break

        desc_parts = [content]
        if extra_attachments:
            # Sanitize attachment filenames to prevent markdown link injection/spoofing
            safe_links = []
            for a in extra_attachments[:3]:
                safe_name = re.sub(r"[\[\]\(\)\n\r]", "_", a.filename)
                if a.is_spoiler():
                    safe_links.append(f"||[{safe_name}]({a.url})||")
                else:
                    safe_links.append(f"[{safe_name}]({a.url})")
            desc_parts.append(f"**Attachments**: {', '.join(safe_links)}")

        desc_parts.append(f"[Jump to message]({message.jump_url})")
        embed.description = "\n\n".join(desc_parts)

        if image_url:
            embed.set_image(url=image_url)
        embed.set_footer(text=f"User ID: {author.id} • Message ID: {message.id}")
        return embed

    # =========================================================================
    # 3. SLASH COMMANDS
    # =========================================================================

    @app_commands.command(name="setup", description="Set up and configure the starboard")
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def starboard_setup_cmd(self, interaction: discord.Interaction) -> None:
        """Open the starboard setup panel (public; results are sent ephemerally)."""
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            await send_result(interaction, "Run this in a server.", ok=False)
            return
        if not perm_check(interaction.user, "starboard", "commands", "starboard setup")[0]:
            await send_result(interaction, "You need **Manage Server** to set up the starboard.", ok=False)
            return
        if not await self._get_db():
            await send_result(interaction, "The database is unavailable right now. Try again in a moment.", ok=False)
            return

        await StarboardSetupPanel.open(interaction, self.bot)

    @app_commands.command(name="leaderboard", description="View the most-starred members and messages")
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def leaderboard(self, interaction: discord.Interaction) -> None:
        """Display starboard engagement leaderboard with top members and messages."""
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command must be run inside a server.", ephemeral=True)
            return

        db = await self._get_db()
        if not db:
            await interaction.response.send_message("Database service currently unavailable.", ephemeral=True)
            return

        await interaction.response.defer()

        stats = await db.get_starboard_stats(guild.id)
        top_members = await db.get_starboard_leaderboard(guild.id, limit=10)
        top_messages = await db.get_starboard_top_messages(guild.id, limit=10)

        view = StarboardLeaderboardView(
            bot=self.bot,
            guild=guild,
            author_id=interaction.user.id,
            top_members=top_members,
            top_messages=top_messages,
            stats=stats,
            view_mode="members",
        )
        buf = await view.render_current_card()
        file = discord.File(buf, filename="starboard_leaderboard.png")
        await interaction.followup.send(file=file, view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Starboard(bot))
