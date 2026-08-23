import asyncio
import logging
from typing import Optional, Any
import discord
from discord import app_commands
from discord.ext import commands

from utils.dehoist_helper import check_member_dehoistable
from utils.autolog_dispatcher import AutoLogDispatcher, deduplicator
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_container,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)
from cogs.moderation.dehoist_ui import DehoistDashboardView

logger = logging.getLogger("dexel.dehoist")


class Dehoist(commands.Cog):
    """
    Advanced Dehoist Cog for Dexel.
    Monitors member nicknames, sanitizes hoisted names, and provides an interactive Components V2 Control Center.
    """

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    # =========================================================================
    # 1. PRIMARY SLASH COMMAND (/dehoist)
    # =========================================================================
    @app_commands.command(
        name="dehoist",
        description="Open the interactive Dehoist Control Center for server nickname sanitization & scans",
    )
    @app_commands.default_permissions(manage_nicknames=True)
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def dehoist(self, interaction: discord.Interaction) -> None:
        """Open the interactive Components V2 Dehoist Control Center."""
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            container = create_v2_card_container(
                title="❌ Server Only Command",
                description="This command can only be executed within a Discord server.",
                accent_color=discord.Color.red(),
            )
            view = ModernV2LayoutView()
            view.add_item(container)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # Check moderator permissions
        if not interaction.user.guild_permissions.manage_nicknames and interaction.user.id != interaction.guild.owner_id:
            container = create_v2_card_container(
                title="🔒 Permission Required",
                description="You require the **Manage Nicknames** permission to configure and run Dehoist operations.",
                accent_color=discord.Color.red(),
            )
            view = ModernV2LayoutView()
            view.add_item(container)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        await interaction.response.defer()

        db = await self._get_db()
        if not db:
            container = create_v2_card_container(
                title="⚠️ Service Unavailable",
                description="Database service is currently initializing or degraded. Please retry in a few moments.",
                accent_color=discord.Color.orange(),
            )
            view = ModernV2LayoutView()
            view.add_item(container)
            await interaction.followup.send(view=view, ephemeral=True)
            return

        config = await db.get_dehoist_config(interaction.guild.id)
        dashboard = DehoistDashboardView(self.bot, interaction.user.id, interaction.guild, config)
        await interaction.followup.send(view=dashboard)

    # =========================================================================
    # 2. AUTONOMOUS BACKGROUND EVENT LISTENERS (Auto-Dehoist)
    # =========================================================================
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Auto-dehoist new members on join if enabled."""
        guild = member.guild
        db = await self._get_db()
        if not db:
            return

        try:
            config = await db.get_dehoist_config(guild.id)
        except Exception as e:
            logger.debug(f"[Dehoist] Failed to fetch config on member join in guild {guild.id}: {e}")
            return

        if not config.get("auto_dehoist_enabled", False):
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
        if deduplicator.is_deduplicated(guild.id, after.id, "NICK_CHANGE"):
            return

        db = await self._get_db()
        if not db:
            return

        try:
            config = await db.get_dehoist_config(guild.id)
        except Exception as e:
            logger.debug(f"[Dehoist] Failed to fetch config on member update in guild {guild.id}: {e}")
            return

        if not config.get("auto_dehoist_enabled", False):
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
