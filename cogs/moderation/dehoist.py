import asyncio
import logging
import time
from typing import Optional, Any, Dict, Tuple
import discord
from discord import app_commands
from discord.ext import commands

from utils.dehoist_helper import check_member_dehoistable
from utils.autolog_dispatcher import AutoLogDispatcher, deduplicator
from utils.decorators import require_bot_in_guild
from utils.permissions import check as perm_check
from utils.rate_limiter import command_cooldown
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_container,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)
from cogs.moderation.dehoist_ui import DehoistSetupPanel
from utils.modules.panel import send_result

logger = logging.getLogger("dexel.dehoist")


class Dehoist(commands.Cog):
    """
    Advanced Dehoist Cog for Dexel.
    Monitors member nicknames, sanitizes hoisted names, and provides an interactive Components V2 Control Center.
    """

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._config_cache: Dict[int, Tuple[float, Dict[str, Any]]] = {}

    def invalidate_config_cache(self, guild_id: int) -> None:
        """Invalidate the cached dehoist configuration for a guild."""
        self._config_cache.pop(guild_id, None)
        if getattr(self.bot, "guild_registry", None):
            self.bot.guild_registry.invalidate(guild_id)

    async def _get_cached_config(self, db: Any, guild_id: int) -> Dict[str, Any]:
        """Fetch dehoist config with 60-second TTL in-memory caching."""
        now = time.monotonic()
        if guild_id in self._config_cache:
            cached_at, cfg = self._config_cache[guild_id]
            if now - cached_at < 60.0:
                return cfg
        cfg = await db.get_module_config("dehoist", guild_id)
        self._config_cache[guild_id] = (now, cfg)
        return cfg

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    @app_commands.command(name="dehoist", description="Clean names that start with symbols to jump to the top of the member list")
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def dehoist(self, interaction: discord.Interaction) -> None:
        """Open the Dehoist setup panel (public; results are sent ephemerally)."""
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await send_result(interaction, "Run this in a server.", ok=False)
            return
        if not perm_check(interaction.user, "dehoist", "commands", "dehoist")[0]:
            await send_result(interaction, "You need **Manage Nicknames** to use Dehoist.", ok=False)
            return
        if not await self._get_db():
            await send_result(interaction, "The database is unavailable right now. Try again in a moment.", ok=False)
            return
        await DehoistSetupPanel.open(interaction, self.bot)

    # =========================================================================
    # 2. AUTONOMOUS BACKGROUND EVENT LISTENERS (Auto-Dehoist)
    # =========================================================================
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Auto-dehoist new members on join if enabled."""
        guild = member.guild
        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(guild.id, "dehoist"):
                return

        db = await self._get_db()
        if not db:
            return

        try:
            config = await self._get_cached_config(db, guild.id)
        except Exception as e:
            logger.debug(f"[Dehoist] Failed to fetch config on member join in guild {guild.id}: {e}")
            return

        bot_member = guild.me
        if not bot_member or not bot_member.guild_permissions.manage_nicknames:
            return

        is_hoisted_val, cleansed_name, skip_reason = check_member_dehoistable(
            member=member,
            bot_member=bot_member,
            config=config,
        )

        if not is_hoisted_val or skip_reason or not cleansed_name:
            return

        old_name = member.display_name
        try:
            deduplicator.mark_action(guild.id, member.id, "NICK_CHANGE")
            await member.edit(nick=cleansed_name, reason="Auto-Dehoist: Cleansed hoisted name on server join")
            logger.info(f"[Dehoist] Auto-dehoisted joiner {member} ({member.id}) in {guild.name}: '{old_name}' -> '{cleansed_name}'")
        except (discord.Forbidden, discord.HTTPException) as e:
            logger.debug(f"[Dehoist] Could not auto-dehoist member {member.id} on join: {e}")
            return
        except Exception as e:
            logger.warning(f"[Dehoist] Unexpected error auto-dehoisting member {member.id} on join: {e}")
            return

        # Record in mod_logs
        try:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=member.id,
                moderator_id=bot_member.id,
                action_type="AUTO-DEHOIST",
                reason=f"Auto-dehoisted on join: '{old_name}' -> '{cleansed_name}'",
            )
        except Exception:
            pass

        # Dispatch AutoLog
        if config.get("log_actions", True):
            log_container = create_v2_card_container(
                title="⚡ Member Auto-Dehoisted (On Join)",
                description=(
                    f"**Target**: {member.mention} (`{member.id}`)\n"
                    f"{EMOJI_REPLYCONT} **Original Name**: `{old_name}`\n"
                    f"{EMOJI_REPLYCONT} **Sanitized Nickname**: `{cleansed_name}`\n"
                    f"{EMOJI_REPLY} **Trigger**: Server Join Event"
                ),
                thumbnail_url=member.display_avatar.url,
                accent_color=COLOR_DEFAULT,
            )
            log_view = ModernV2LayoutView()
            log_view.add_item(log_container)
            await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "automod", log_view)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """Auto-dehoist existing members when they update their nickname or display name."""
        if before.display_name == after.display_name:
            return

        guild = after.guild
        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(guild.id, "dehoist"):
                return

        if deduplicator.is_deduplicated(guild.id, after.id, "NICK_CHANGE"):
            return

        db = await self._get_db()
        if not db:
            return

        try:
            config = await self._get_cached_config(db, guild.id)
        except Exception as e:
            logger.debug(f"[Dehoist] Failed to fetch config on member update in guild {guild.id}: {e}")
            return

        bot_member = guild.me
        if not bot_member or not bot_member.guild_permissions.manage_nicknames:
            return

        is_hoisted_val, cleansed_name, skip_reason = check_member_dehoistable(
            member=after,
            bot_member=bot_member,
            config=config,
        )

        if not is_hoisted_val or skip_reason or not cleansed_name:
            return

        old_name = after.display_name
        try:
            deduplicator.mark_action(guild.id, after.id, "NICK_CHANGE")
            await after.edit(nick=cleansed_name, reason="Auto-Dehoist: Cleansed hoisted name on profile update")
            logger.info(f"[Dehoist] Auto-dehoisted member {after} ({after.id}) in {guild.name}: '{old_name}' -> '{cleansed_name}'")
        except (discord.Forbidden, discord.HTTPException) as e:
            logger.debug(f"[Dehoist] Could not auto-dehoist member {after.id} on update: {e}")
            return
        except Exception as e:
            logger.warning(f"[Dehoist] Unexpected error auto-dehoisting member {after.id} on update: {e}")
            return

        # Record in mod_logs
        try:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=after.id,
                moderator_id=bot_member.id,
                action_type="AUTO-DEHOIST",
                reason=f"Auto-dehoisted on name update: '{old_name}' -> '{cleansed_name}'",
            )
        except Exception:
            pass

        # Dispatch AutoLog
        if config.get("log_actions", True):
            log_container = create_v2_card_container(
                title="⚡ Member Auto-Dehoisted (Profile Update)",
                description=(
                    f"**Target**: {after.mention} (`{after.id}`)\n"
                    f"{EMOJI_REPLYCONT} **Attempted Name**: `{old_name}`\n"
                    f"{EMOJI_REPLYCONT} **Sanitized Nickname**: `{cleansed_name}`\n"
                    f"{EMOJI_REPLY} **Trigger**: Nickname / Profile Change"
                ),
                thumbnail_url=after.display_avatar.url,
                accent_color=COLOR_DEFAULT,
            )
            log_view = ModernV2LayoutView()
            log_view.add_item(log_container)
            await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "automod", log_view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Dehoist(bot))
