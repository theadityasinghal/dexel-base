import asyncio
from datetime import datetime, timezone
import logging
import time
from typing import Optional, Any, Dict, Set, Union, Tuple
import discord
from discord.ext import commands

from utils.ui import COLOR_DEFAULT, ModernV2LayoutView, create_v2_card_view, create_v2_card_container
from utils.members import resolve_member
from utils.permissions import check as perm_check

logger = logging.getLogger("dexel.autolog")


# In-memory deduplication tracker with timestamp TTL (e.g. 15 seconds)
class ActionDeduplicator:
    def __init__(self, ttl_seconds: float = 15.0):
        self.ttl = ttl_seconds
        self._cache: Dict[str, float] = {}

    def _cleanup(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._cache.items() if now - v > self.ttl]
        for k in expired:
            self._cache.pop(k, None)

    def mark_action(self, guild_id: int, target_id: int, action: str) -> None:
        self._cleanup()
        key = f"{guild_id}:{target_id}:{action.lower()}"
        self._cache[key] = time.monotonic()

    def unmark_action(self, guild_id: int, target_id: int, action: str) -> None:
        key = f"{guild_id}:{target_id}:{action.lower()}"
        self._cache.pop(key, None)

    def is_deduplicated(self, guild_id: int, target_id: int, action: str) -> bool:
        self._cleanup()
        key = f"{guild_id}:{target_id}:{action.lower()}"
        return key in self._cache


deduplicator = ActionDeduplicator()


# --- Interactive Mod Action Buttons for Log Views ---
class ModActionLogView(ModernV2LayoutView):
    """Interactive Components V2 view attached to AutoLog moderation cards (e.g. Bans, Timeouts, Kicks)."""

    def __init__(
        self,
        bot: commands.Bot,
        guild_id: int,
        target_id: int,
        action_type: str,
        card_container: Optional[Any] = None,
        timeout: Optional[float] = None,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.guild_id = guild_id
        self.target_id = target_id
        self.action_type = action_type.upper()
        self.disabled_state: Optional[str] = None
        self.card_container = card_container
        self._setup_buttons()

    def set_card_container(self, container: Any) -> None:
        self.card_container = container
        self._setup_buttons()

    def _setup_buttons(self) -> None:
        self.clear_items()
        if self.card_container:
            self.add_item(self.card_container)

        container = discord.ui.Container()
        row = discord.ui.ActionRow()

        if self.action_type in ("BAN", "TEMPBAN"):
            unban_btn = discord.ui.Button(
                label=self.disabled_state or "Unban User",
                style=discord.ButtonStyle.secondary if self.disabled_state else discord.ButtonStyle.danger,
                disabled=bool(self.disabled_state),
                emoji="🔓",
            )
            unban_btn.callback = self._on_unban_clicked
            row.add_item(unban_btn)

        elif self.action_type == "TIMEOUT":
            untimeout_btn = discord.ui.Button(
                label=self.disabled_state or "Remove Timeout",
                style=discord.ButtonStyle.secondary if self.disabled_state else discord.ButtonStyle.primary,
                disabled=bool(self.disabled_state),
                emoji="🔊",
            )
            untimeout_btn.callback = self._on_untimeout_clicked
            row.add_item(untimeout_btn)

        history_btn = discord.ui.Button(
            label="Mod History",
            style=discord.ButtonStyle.secondary,
            emoji="📜",
        )
        history_btn.callback = self._on_history_clicked
        row.add_item(history_btn)

        container.add_item(row)
        self.add_item(container)

    async def _on_unban_clicked(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("This action can only be performed in a server.", ephemeral=True)
            return

        allowed, reason = perm_check(interaction.user, "moderation", "components", "log_unban")
        if not allowed:
            await interaction.response.send_message(reason, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        # Same service as /unban: deduplicator, unban, mod log, tempban cleanup and AutoLog.
        cog = self.bot.get_cog("Moderation")
        if cog is None:
            await interaction.followup.send("❌ Moderation isn't loaded right now. Try again in a moment.", ephemeral=True)
            return
        try:
            user_obj = await self.bot.fetch_user(self.target_id)
        except discord.HTTPException:
            await interaction.followup.send("❌ I couldn't find that user.", ephemeral=True)
            return
        ok, msg, _ = await cog.unban_user(interaction.guild, interaction.user, user_obj, reason="Unbanned with the AutoLog button")
        if not ok:
            await interaction.followup.send(f"❌ {msg}", ephemeral=True)
            return

        self.disabled_state = f"Unbanned by {interaction.user.name}"
        self._setup_buttons()

        try:
            if interaction.message:
                await interaction.message.edit(view=self)
        except Exception:
            pass

        await interaction.followup.send(f"✅ Successfully unbanned <@{self.target_id}>.", ephemeral=True)

    async def _on_untimeout_clicked(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("This action can only be performed in a server.", ephemeral=True)
            return

        allowed, reason = perm_check(interaction.user, "moderation", "components", "log_untimeout")
        if not allowed:
            await interaction.response.send_message(reason, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        target_member = await resolve_member(interaction.guild, self.target_id)
        if not target_member:
            await interaction.followup.send("❌ Target member is no longer in this server.", ephemeral=True)
            return

        # Same service as /untimeout: hierarchy, deduplicator, timeout removal, mod log and AutoLog.
        cog = self.bot.get_cog("Moderation")
        if cog is None:
            await interaction.followup.send("❌ Moderation isn't loaded right now. Try again in a moment.", ephemeral=True)
            return
        ok, msg, _ = await cog.untimeout_member(interaction.guild, interaction.user, target_member, reason="Timeout removed with the AutoLog button")
        if not ok:
            await interaction.followup.send(f"❌ {msg}", ephemeral=True)
            return

        self.disabled_state = f"Timeout Removed by {interaction.user.name}"
        self._setup_buttons()

        try:
            if interaction.message:
                await interaction.message.edit(view=self)
        except Exception:
            pass

        await interaction.followup.send(f"✅ Successfully removed timeout for {target_member.mention}.", ephemeral=True)

    async def _on_history_clicked(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("This action can only be performed in a server.", ephemeral=True)
            return

        allowed, reason = perm_check(interaction.user, "moderation", "components", "log_history")
        if not allowed:
            await interaction.response.send_message(reason, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        db = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("❌ Database service unavailable.", ephemeral=True)
            return

        logs = await db.get_mod_logs(guild_id=self.guild_id, target_id=self.target_id, limit=10)
        if not logs:
            view = create_v2_card_view(
                title="Moderation History",
                description=f"No moderation history recorded for <@{self.target_id}>.",
            )
            await interaction.followup.send(view=view, ephemeral=True)
            return

        badge_map = {
            "BAN": "🔨 Ban",
            "TEMPBAN": "⏳ Tempban",
            "UNBAN": "🟢 Unban",
            "KICK": "👢 Kick",
            "TIMEOUT": "⏱️ Timeout",
            "UNTIMEOUT": "🔊 Untimeout",
        }

        lines = []
        for entry in logs:
            badge = badge_map.get(entry["action_type"], entry["action_type"])
            created_ts = int(entry["created_at"].timestamp())
            mod_str = f"<@{entry['moderator_id']}>"
            reason_str = (entry["reason"] or "No reason provided").replace("\n", " ")
            if len(reason_str) > 150:
                reason_str = reason_str[:147] + "..."
            lines.append(f"**{badge}** by {mod_str} (<t:{created_ts}:R>)\n└ *Reason:* {reason_str}")

        view = create_v2_card_view(
            title=f"Moderation History: User {self.target_id}",
            description="\n\n".join(lines)[:3500],
            footer=f"Showing recent {len(logs)} records",
        )
        await interaction.followup.send(view=view, ephemeral=True)


# --- AutoLog Dispatcher Service ---
class AutoLogDispatcher:
    """Centralized dispatcher to deliver structured Components V2 cards to the single master autolog channel."""

    _config_cache: Dict[int, Tuple[float, Dict[str, Any]]] = {}
    _clearing_channels: Set[int] = set()

    @classmethod
    async def _clear_channel_if_deleted(cls, db: Any, guild_id: int) -> None:
        """Atomically clear deleted log channel from database with in-memory throttling."""
        if guild_id in cls._clearing_channels:
            return
        cls._clearing_channels.add(guild_id)
        try:
            cls.invalidate_config_cache(guild_id)
            if db:
                await db.update_module_config("autolog", guild_id, channel_id=None)
        except Exception as e:
            logger.debug(f"[AutoLog] Error clearing deleted channel for guild {guild_id}: {e}")
        finally:
            cls._clearing_channels.discard(guild_id)

    @classmethod
    def invalidate_config_cache(cls, guild_id: int) -> None:
        """Invalidate the cached autolog configuration for a guild."""
        cls._config_cache.pop(guild_id, None)
        try:
            from utils.config_cache import ConfigCacheManager
            ConfigCacheManager.invalidate_guild(None, guild_id, "autolog")
        except Exception:
            pass

    @classmethod
    async def is_active(cls, bot: commands.Bot, guild_id: Optional[int]) -> bool:
        """Fast-path check whether autolog is active for a guild."""
        if not guild_id:
            return False
        if getattr(bot, "guild_registry", None):
            return await bot.guild_registry.is_config_active(guild_id, "autolog")
        return False

    # Backward-compatible alias
    invalidate_cache = invalidate_config_cache

    @classmethod
    async def _get_cached_config(cls, db: Any, guild_id: int) -> Dict[str, Any]:
        """Fetch autolog config with 60-second TTL in-memory caching."""
        now = time.monotonic()
        if guild_id in cls._config_cache:
            cached_at, cfg = cls._config_cache[guild_id]
            if now - cached_at < 60.0:
                return cfg
        cfg = await db.get_module_config("autolog", guild_id)
        cls._config_cache[guild_id] = (now, cfg)
        return cfg

    @classmethod
    async def dispatch(
        cls,
        bot: commands.Bot,
        guild: discord.Guild,
        event_category: str,
        event_type: str,
        embed: Optional[Union[discord.Embed, ModernV2LayoutView, Any]] = None,
        view: Optional[discord.ui.View] = None,
    ) -> Optional[discord.Message]:
        """Check configuration, convert card to Components V2 LayoutView, deliver to master channel, and increment stats."""
        db = getattr(bot, "db_manager", None)
        if not db and getattr(bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(bot.db_pool)

        if not db:
            logger.warning(f"[AutoLog] Cannot dispatch '{event_type}' for guild {guild.id if guild else 'Unknown'}: Database manager is not connected.")
            return None

        if not guild:
            logger.debug(f"[AutoLog] Cannot dispatch '{event_type}': Guild object is None.")
            return None

        try:
            config = await cls._get_cached_config(db, guild.id)
        except Exception as e:
            logger.error(f"[AutoLog] Failed to fetch autolog config for guild {guild.id} ({guild.name}): {e}", exc_info=True)
            return None

        # Check if master logging is enabled
        if not config.get("enabled", False):
            logger.debug(f"[AutoLog] Skipped '{event_type}' for guild {guild.id} ({guild.name}): Master AutoLog is disabled.")
            return None

        # Check toggle for specific event_type
        toggle_key = f"log_{event_type}"
        if toggle_key in config and not config[toggle_key]:
            logger.debug(f"[AutoLog] Skipped '{event_type}' for guild {guild.id} ({guild.name}): Event toggle '{toggle_key}' is OFF.")
            return None

        channel_id = config.get("channel_id")
        if not channel_id:
            logger.debug(f"[AutoLog] Skipped '{event_type}' for guild {guild.id} ({guild.name}): No master AutoLog channel configured.")
            return None

        channel = guild.get_channel(channel_id)
        if not channel:
            try:
                channel = await bot.fetch_channel(channel_id)
            except discord.NotFound:
                logger.warning(f"[AutoLog] Guild {guild.id} ({guild.name}) configured channel {channel_id} was deleted (404 Not Found). Invalidation in progress.")
                asyncio.create_task(cls._clear_channel_if_deleted(db, guild.id))
                return None
            except discord.HTTPException as e:
                logger.warning(f"[AutoLog] Guild {guild.id} ({guild.name}) configured channel {channel_id} could not be fetched: {e}")
                return None

        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            logger.warning(f"[AutoLog] Configured channel {channel_id} in guild {guild.id} is {type(channel)}, expected TextChannel or Thread.")
            return None

        me = guild.me
        if me:
            perms = channel.permissions_for(me)
            if not perms.view_channel or not perms.send_messages or not perms.embed_links:
                logger.warning(f"[AutoLog] Bot lacks permissions (view/send/embed) in guild {guild.id} channel #{channel.name} ({channel_id}). Skipping dispatch without wiping config.")
                return None

        # Assemble Components V2 Card
        final_view: Optional[ModernV2LayoutView] = None
        if isinstance(embed, ModernV2LayoutView):
            final_view = embed
        elif isinstance(embed, discord.Embed):
            fields_list = [(f.name, f.value, f.inline) for f in embed.fields]
            thumb = embed.thumbnail.url if embed.thumbnail else (embed.author.icon_url if embed.author else None)
            foot = embed.footer.text if embed.footer else None

            subtitle = f"**{embed.author.name}**" if (embed.author and embed.author.name) else None

            card_container = create_v2_card_container(
                title=embed.title,
                subtitle=subtitle,
                description=embed.description,
                fields=fields_list,
                footer=foot,
                thumbnail_url=thumb,
                accent_color=embed.color if (embed.color and embed.color != COLOR_DEFAULT) else None,
                include_divider=True,
            )

            if isinstance(view, ModActionLogView):
                view.set_card_container(card_container)
                final_view = view
            elif isinstance(view, ModernV2LayoutView):
                # view.children is a copy, so build a new view with the card first, then the view's items.
                final_view = ModernV2LayoutView(timeout=None)
                if card_container:
                    final_view.add_item(card_container)
                for child in list(view.children):
                    view.remove_item(child)
                    final_view.add_item(child)
            else:
                final_view = ModernV2LayoutView(timeout=None)
                if card_container:
                    final_view.add_item(card_container)
                if view:
                    for child in view.children:
                        final_view.add_item(child)
        else:
            if isinstance(view, ModernV2LayoutView):
                final_view = view
            else:
                final_view = ModernV2LayoutView(timeout=None)
                if view:
                    for child in view.children:
                        final_view.add_item(child)

        try:
            message = await channel.send(view=final_view)
            logger.debug(f"[AutoLog] Successfully logged '{event_category}:{event_type}' in guild {guild.id} (#{channel.name})")
            # Increment aggregated daily stats in background
            asyncio.create_task(db.increment_autolog_count(guild.id, event_category, event_type))
            return message
        except discord.NotFound as e:
            logger.warning(f"[AutoLog] Guild {guild.id} ({guild.name}) configured channel {channel_id} was deleted (404 Not Found: {e}). Clearing autolog channel configuration.")
            asyncio.create_task(cls._clear_channel_if_deleted(db, guild.id))
            return None
        except discord.Forbidden as e:
            logger.warning(f"[AutoLog] Guild {guild.id} ({guild.name}) cannot send to channel {channel_id} (403 Forbidden: {e}). Skipping dispatch without wiping config.")
            return None
        except Exception as e:
            logger.error(f"[AutoLog] Error dispatching to guild {guild.id} channel {channel_id}: {e}", exc_info=True)
            return None
