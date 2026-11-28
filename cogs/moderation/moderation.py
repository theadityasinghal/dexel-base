import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple, Union

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.autolog_dispatcher import AutoLogDispatcher, ModActionLogView, deduplicator
from utils.decorators import require_bot_in_guild
from utils.permissions import check as perm_check, require_perm
from utils.rate_limiter import command_cooldown
from utils.time_parser import parse_relative_time
from utils.ui import (
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_view,
    create_v2_card_container,
)
from utils.members import resolve_member

logger = logging.getLogger("dexel.moderation")

MODULE = "moderation"


def parse_duration_seconds(duration_str: str) -> Optional[int]:
    """Parse duration strings like 30s, 15m, 2h, 1h30m, 1d, 7d, 2w into seconds."""
    td = parse_relative_time(duration_str)
    if td:
        return int(td.total_seconds())
    match = re.fullmatch(r"(\d+)\s*([smhdw])", duration_str.strip().lower())
    if not match:
        return None
    amount, unit = int(match.group(1)), match.group(2)
    multiplier = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
    return amount * multiplier


def check_hierarchy(
    moderator: discord.Member,
    target: discord.Member,
    bot_member: discord.Member,
) -> Optional[str]:
    """Check role hierarchy between moderator, target, and bot. Returns error message if check fails."""
    if target.id == moderator.guild.owner_id:
        return "You cannot moderate the server owner."
    if target.id == moderator.id:
        return "You cannot perform moderation actions on yourself."
    if target.id == moderator.guild.me.id:
        return "I cannot perform moderation actions on myself."
    if target.top_role >= moderator.top_role and moderator.id != moderator.guild.owner_id:
        return f"You cannot moderate {target.mention} because their top role ({target.top_role.name}) is higher than or equal to yours ({moderator.top_role.name})."
    if target.top_role >= bot_member.top_role:
        return f"I cannot moderate {target.mention} because their top role ({target.top_role.name}) is higher than or equal to my top role ({bot_member.top_role.name})."
    return None


async def notify_moderated_user(
    target: Union[discord.User, discord.Member],
    guild: discord.Guild,
    action: str,
    reason: str,
    duration: Optional[str] = None,
) -> bool:
    """Send a DM to the target user notifying them of a moderation action via Components V2."""
    try:
        fields = [
            ("Server", guild.name, True),
            ("Action", action, True),
        ]
        if duration:
            fields.append(("Duration", duration, True))
        fields.append(("Reason", reason, False))

        view = create_v2_card_view(
            title=f"Moderation Notice: {action}",
            description=f"A moderation action was taken against your account in **{guild.name}**.",
            fields=fields,
            thumbnail_url=guild.icon.url if guild.icon else None,
            accent_color=COLOR_DEFAULT,
        )
        await target.send(view=view)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


def protected_channels(guild: discord.Guild) -> set:
    """Community channels Discord won't let us delete (rules, updates, safety alerts)."""
    protected = {
        getattr(guild, "rules_channel", None),
        getattr(guild, "public_updates_channel", None),
        getattr(guild, "safety_alerts_channel", None),
    }
    protected.discard(None)
    return protected


class NukeConfirmView(ModernV2LayoutView):
    """Interactive confirmation prompt before executing a channel nuke."""

    def __init__(
        self,
        bot: commands.Bot,
        moderator: discord.Member,
        target_channel: discord.TextChannel,
        reason: Optional[str] = None,
        preserve_pins: bool = False,
        timeout: float = 45.0,
        cog: Optional["Moderation"] = None,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.cog = cog
        self.moderator = moderator
        self.target_channel = target_channel
        self.reason = reason or "No reason provided."
        self.preserve_pins = preserve_pins
        self.confirmed = False
        self.message: Optional[Union[discord.Message, discord.InteractionMessage, discord.WebhookMessage]] = None
        self._setup_view()

    def _setup_view(self) -> None:
        self.clear_items()
        container = create_v2_card_container(
            title="⚠️ Confirm Channel Nuke",
            description=(
                f"Are you sure you want to nuke {self.target_channel.mention} (`#{self.target_channel.name}`)?\n\n"
                f"{EMOJI_REPLYCONT} All messages and attachments will be **permanently wiped**.\n"
                f"{EMOJI_REPLYCONT} The channel will be re-created with identical permissions, topic, and category.\n"
                f"{EMOJI_REPLYCONT} Pinned messages will be **{'preserved & reposted' if self.preserve_pins else 'deleted'}**.\n"
                f"{EMOJI_REPLY} This action **cannot** be undone."
            ),
            fields=[
                ("Channel", f"{self.target_channel.mention} (`{self.target_channel.id}`)", True),
                ("Moderator", self.moderator.mention, True),
                ("Preserve Pins", "Enabled" if self.preserve_pins else "Disabled", True),
                ("Reason", self.reason, False),
            ],
            accent_color=COLOR_DEFAULT,
        )

        row = discord.ui.ActionRow()
        confirm_btn = discord.ui.Button(
            label="Confirm Nuke",
            style=discord.ButtonStyle.danger,
            emoji="💣",
        )
        confirm_btn.callback = self._on_confirm
        cancel_btn = discord.ui.Button(
            label="Cancel",
            style=discord.ButtonStyle.secondary,
            emoji="✖️",
        )
        cancel_btn.callback = self._on_cancel
        row.add_item(confirm_btn)
        row.add_item(cancel_btn)

        if container:
            container.add_item(row)
            self.add_item(container)
        else:
            self.add_item(row)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.moderator.id:
            await interaction.response.send_message(
                "Only the moderator who initiated this nuke command can confirm or cancel it.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        if self.confirmed:
            return
        if self.message:
            try:
                view = create_v2_card_view(
                    title="Channel Nuke Cancelled",
                    description=f"The nuke operation for {self.target_channel.mention} timed out and was cancelled.",
                    accent_color=COLOR_DEFAULT,
                )
                await self.message.edit(view=view)
            except (discord.NotFound, discord.HTTPException):
                pass

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        view = create_v2_card_view(
            title="Channel Nuke Cancelled",
            description=f"Nuke operation for {self.target_channel.mention} was cancelled by {self.moderator.mention}.",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.response.edit_message(view=view)

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        allowed, reason = perm_check(interaction.user, MODULE, "components", "nuke_confirm", channel=self.target_channel)
        if not allowed:
            await interaction.response.send_message(reason, ephemeral=True)
            return
        self.confirmed = True
        self.stop()

        guild = self.target_channel.guild
        if not guild or not guild.me.guild_permissions.manage_channels:
            await interaction.response.send_message(
                "I do not have permission (`Manage Channels`) to nuke this channel.",
                ephemeral=True,
            )
            return

        # Check Community protected channels
        if self.target_channel in protected_channels(guild):
            await interaction.response.send_message(
                f"Cannot nuke {self.target_channel.mention}: Channel is protected by Community server settings.",
                ephemeral=True,
            )
            return

        cog = self.cog or self.bot.get_cog("Moderation")
        if cog is None:
            await interaction.response.send_message("Moderation isn't loaded right now. Try again in a moment.", ephemeral=True)
            return

        # Defer the interaction update
        try:
            await interaction.response.defer(ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            pass

        orig_name = self.target_channel.name
        ok, message, new_channel = await cog.nuke_channel(
            guild,
            self.moderator,
            self.target_channel,
            self.reason,
            preserve_pins=self.preserve_pins,
        )
        if not ok:
            try:
                await interaction.followup.send(message, ephemeral=True)
            except Exception:
                pass
            return

        # Send completion followup if command was executed from another channel
        if self.target_channel.id != interaction.channel_id:
            try:
                completion_view = create_v2_card_view(
                    title="Channel Nuked Successfully",
                    description=f"Successfully nuked {self.target_channel.mention} (`#{orig_name}`) and recreated it as {new_channel.mention}.",
                    accent_color=COLOR_DEFAULT,
                )
                await interaction.followup.send(view=completion_view, ephemeral=True)
            except Exception:
                pass


class Moderation(commands.Cog):
    """Advanced moderation cog providing ban, tempban, kick, timeout, unban, untimeout, slowmode, nuke, and modlogs."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.check_temp_bans.start()

    async def cog_unload(self) -> None:
        self.check_temp_bans.cancel()

    @tasks.loop(minutes=1)
    async def check_temp_bans(self) -> None:
        """Background task checking for expired tempbans every minute."""
        db = getattr(self.bot, "db_manager", None)
        if not db:
            return

        try:
            expired = await db.get_expired_temp_bans()
            for record in expired:
                guild_id, user_id = record["guild_id"], record["user_id"]
                guild = self.bot.get_guild(guild_id)
                if not guild:
                    # Shard or guild not yet cached/ready; skip deletion to retry next minute
                    continue

                unbanned_successfully = False
                deduplicator.mark_action(guild_id, user_id, "UNBAN")
                try:
                    user_obj = discord.Object(id=user_id)
                    await guild.unban(user_obj, reason="Tempban duration expired (Automatic Unban)")
                    unbanned_successfully = True
                    await db.add_mod_log(
                        guild_id=guild_id,
                        target_id=user_id,
                        moderator_id=self.bot.user.id if self.bot.user else 0,
                        action_type="UNBAN",
                        reason="Tempban duration expired (Automatic Unban)",
                    )

                    # Dispatch to AutoLog
                    autolog_embed = discord.Embed(
                        title="Auto Unban (Tempban Expired)",
                        description=f"Temporary ban expired for <@{user_id}> (`{user_id}`). User unbanned automatically.",
                        color=COLOR_DEFAULT,
                    )
                    autolog_embed.add_field(name="Target", value=f"<@{user_id}> (`{user_id}`)", inline=True)
                    autolog_embed.add_field(name="Moderator", value="Dexel System", inline=True)
                    autolog_embed.add_field(name="Reason", value="Tempban duration expired", inline=False)
                    await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "unbans", autolog_embed)
                except discord.NotFound:
                    # User was already unbanned manually
                    unbanned_successfully = True
                except (discord.Forbidden, discord.HTTPException) as err:
                    deduplicator.unmark_action(guild_id, user_id, "UNBAN")
                    # Keep the row: the next tick tries again (deleting it would make the ban permanent).
                    logger.warning(f"[Moderation] Could not auto-unban user {user_id} in guild {guild_id}: {err}")
                    unbanned_successfully = False

                if unbanned_successfully:
                    await db.remove_temp_ban(guild_id, user_id)

                await asyncio.sleep(0.5)  # Safe rate-limit pacing between unbans
        except Exception as e:
            logger.error(f"[Moderation] Error in check_temp_bans loop: {e}", exc_info=True)

    @check_temp_bans.before_loop
    async def before_check_temp_bans(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------------------------------ services
    # Shared by the slash commands below, the nuke confirm view and the AI moderation tools
    # (utils/agent/modules/moderation.py). They take guild / member objects (never an Interaction),
    # do the hierarchy checks, deduplicator marking, the Discord call, the DM, the mod log and the
    # AutoLog card, and return (ok, message, info). Member permissions are checked by the caller.

    def _db(self) -> Any:
        return getattr(self.bot, "db_manager", None)

    @staticmethod
    def _hierarchy_error(guild: discord.Guild, moderator: Any, target: Any) -> Optional[str]:
        """check_hierarchy, when both sides are server members (a plain User has no roles)."""
        if target is None or not hasattr(moderator, "top_role") or not hasattr(target, "top_role"):
            return None
        return check_hierarchy(moderator, target, guild.me)

    async def ban_member(
        self,
        guild: discord.Guild,
        moderator: Union[discord.Member, discord.User],
        user: Union[discord.User, discord.Member],
        reason: Optional[str] = None,
        *,
        delete_message_history: Optional[str] = None,
        duration: Optional[str] = None,
        notify_user: bool = True,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Ban (or tempban when ``duration`` is set) a user. info: dm_sent, unban_at, tempban_seconds."""
        mod_reason = reason or "No reason provided."
        delete_seconds = 0
        if delete_message_history:
            parsed_del = parse_duration_seconds(delete_message_history)
            if parsed_del is None:
                return False, "Invalid `delete_message_history` format. Use values like `30m`, `2h`, `1d`, `7d`.", {}
            if parsed_del > 604800:
                return False, "`delete_message_history` cannot exceed 7 days (7d).", {}
            delete_seconds = parsed_del

        tempban_seconds = None
        unban_at = None
        if duration:
            tempban_seconds = parse_duration_seconds(duration)
            if tempban_seconds is None or tempban_seconds <= 0:
                return False, "Invalid `duration` format. Use values like `30m`, `2h`, `7d`.", {}
            unban_at = datetime.now(timezone.utc) + timedelta(seconds=tempban_seconds)

        # Hierarchy check if member is in guild
        member = await resolve_member(guild, user.id)
        err = self._hierarchy_error(guild, moderator, member)
        if err:
            return False, err, {}

        dm_sent = False
        if notify_user:
            dm_sent = await notify_moderated_user(
                target=user,
                guild=guild,
                action="Temporarily Banned" if duration else "Banned",
                reason=mod_reason,
                duration=duration,
            )

        # Pre-mark deduplicator before Discord API call to prevent race condition with gateway event listener
        deduplicator.mark_action(guild.id, user.id, "BAN")
        try:
            await guild.ban(
                user,
                reason=f"{mod_reason} (By {moderator})",
                delete_message_seconds=delete_seconds,
            )
        except discord.Forbidden:
            deduplicator.unmark_action(guild.id, user.id, "BAN")
            return False, "I do not have permissions to ban this user.", {}
        except discord.HTTPException as e:
            deduplicator.unmark_action(guild.id, user.id, "BAN")
            return False, f"Failed to ban user: {e}", {}

        db = self._db()
        if db:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=user.id,
                moderator_id=moderator.id,
                action_type="TEMPBAN" if duration else "BAN",
                reason=mod_reason,
                duration_seconds=tempban_seconds,
            )
            if duration and unban_at:
                await db.add_temp_ban(guild_id=guild.id, user_id=user.id, unban_at=unban_at)

        # Dispatch Rich Mod Action Card to AutoLog channel
        autolog_embed = discord.Embed(
            title=f"Member Banned {'(Temporary)' if duration else '(Permanent)'}",
            color=COLOR_DEFAULT,
        )
        autolog_embed.set_author(name=f"{user} ({user.id})", icon_url=user.display_avatar.url)
        autolog_embed.add_field(name="Target", value=f"{user.mention} (`{user.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{moderator.mention} (`{moderator.id}`)", inline=True)
        if duration and unban_at:
            autolog_embed.add_field(name="Duration", value=f"`{duration}` (Expires <t:{int(unban_at.timestamp())}:R>)", inline=True)
        if delete_message_history:
            autolog_embed.add_field(name="Purged Messages", value=f"`{delete_message_history}`", inline=True)
        autolog_embed.add_field(name="DM Status", value="Sent" if dm_sent else ("Disabled" if not notify_user else "Blocked"), inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=user.display_avatar.url)
        action_view = ModActionLogView(self.bot, guild.id, user.id, action_type="TEMPBAN" if duration else "BAN")
        await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "bans", autolog_embed, view=action_view)

        name = getattr(user, "display_name", None) or str(user)
        what = f"Banned {name} for {duration}" if duration else f"Banned {name}"
        return True, f"{what}.", {"dm_sent": dm_sent, "unban_at": unban_at, "tempban_seconds": tempban_seconds}

    async def kick_member(
        self,
        guild: discord.Guild,
        moderator: Union[discord.Member, discord.User],
        member: discord.Member,
        reason: Optional[str] = None,
        *,
        notify_user: bool = True,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Kick a member. info: dm_sent."""
        mod_reason = reason or "No reason provided."
        err = self._hierarchy_error(guild, moderator, member)
        if err:
            return False, err, {}

        dm_sent = False
        if notify_user:
            dm_sent = await notify_moderated_user(target=member, guild=guild, action="Kicked", reason=mod_reason)

        # Pre-mark deduplicator before Discord API call to prevent race condition with gateway event listener
        deduplicator.mark_action(guild.id, member.id, "KICK")
        try:
            await member.kick(reason=f"{mod_reason} (By {moderator})")
        except discord.Forbidden:
            deduplicator.unmark_action(guild.id, member.id, "KICK")
            return False, "I do not have permissions to kick this user.", {}
        except discord.HTTPException as e:
            deduplicator.unmark_action(guild.id, member.id, "KICK")
            return False, f"Failed to kick user: {e}", {}

        db = self._db()
        if db:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=member.id,
                moderator_id=moderator.id,
                action_type="KICK",
                reason=mod_reason,
            )

        autolog_embed = discord.Embed(title="Member Kicked", color=COLOR_DEFAULT)
        autolog_embed.set_author(name=f"{member} ({member.id})", icon_url=member.display_avatar.url)
        autolog_embed.add_field(name="Target", value=f"{member.mention} (`{member.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{moderator.mention} (`{moderator.id}`)", inline=True)
        autolog_embed.add_field(name="DM Status", value="Sent" if dm_sent else ("Disabled" if not notify_user else "Blocked"), inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=member.display_avatar.url)
        action_view = ModActionLogView(self.bot, guild.id, member.id, action_type="KICK")
        await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "kicks", autolog_embed, view=action_view)

        return True, f"Kicked {member.display_name}.", {"dm_sent": dm_sent}

    async def timeout_member(
        self,
        guild: discord.Guild,
        moderator: Union[discord.Member, discord.User],
        member: discord.Member,
        duration: str,
        reason: Optional[str] = None,
        *,
        notify_user: bool = True,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Time a member out for ``duration`` (5m, 1h, 28d). "0s"/"remove" lifts it instead.

        info: dm_sent, until, seconds; or lifted=True when the timeout was removed.
        """
        mod_reason = reason or "No reason provided."
        err = self._hierarchy_error(guild, moderator, member)
        if err:
            return False, err, {}

        if duration.strip().lower() in ("0", "0s", "remove", "untimeout"):
            ok, message, info = await self.untimeout_member(guild, moderator, member, reason)
            return ok, message, {**info, "lifted": True}

        seconds = parse_duration_seconds(duration)
        if seconds is None or seconds <= 0:
            return False, "Invalid `duration` format. Use values like `5m`, `1h`, `1d`, `7d`, or `28d`.", {}
        if seconds > 2419200:  # 28 days
            return False, "Timeout duration cannot exceed 28 days.", {}

        until = datetime.now(timezone.utc) + timedelta(seconds=seconds)

        dm_sent = False
        if notify_user:
            dm_sent = await notify_moderated_user(
                target=member, guild=guild, action="Timed Out", reason=mod_reason, duration=duration
            )

        # Pre-mark deduplicator before Discord API call to prevent race condition with gateway event listener
        deduplicator.mark_action(guild.id, member.id, "TIMEOUT")
        try:
            await member.timeout(until, reason=f"{mod_reason} (By {moderator})")
        except discord.Forbidden:
            deduplicator.unmark_action(guild.id, member.id, "TIMEOUT")
            return False, "I do not have permissions to timeout this user.", {}
        except discord.HTTPException as e:
            deduplicator.unmark_action(guild.id, member.id, "TIMEOUT")
            return False, f"Failed to timeout user: {e}", {}

        db = self._db()
        if db:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=member.id,
                moderator_id=moderator.id,
                action_type="TIMEOUT",
                reason=mod_reason,
                duration_seconds=seconds,
            )

        autolog_embed = discord.Embed(title="Member Timed Out", color=COLOR_DEFAULT)
        autolog_embed.set_author(name=f"{member} ({member.id})", icon_url=member.display_avatar.url)
        autolog_embed.add_field(name="Target", value=f"{member.mention} (`{member.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{moderator.mention} (`{moderator.id}`)", inline=True)
        autolog_embed.add_field(name="Duration", value=f"`{duration}` (Expires <t:{int(until.timestamp())}:R>)", inline=True)
        autolog_embed.add_field(name="DM Status", value="Sent" if dm_sent else ("Disabled" if not notify_user else "Blocked"), inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=member.display_avatar.url)
        action_view = ModActionLogView(self.bot, guild.id, member.id, action_type="TIMEOUT")
        await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "timeouts", autolog_embed, view=action_view)

        return True, f"Timed out {member.display_name} for {duration}.", {"dm_sent": dm_sent, "until": until, "seconds": seconds}

    async def untimeout_member(
        self,
        guild: discord.Guild,
        moderator: Union[discord.Member, discord.User],
        member: discord.Member,
        reason: Optional[str] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Lift a member's timeout."""
        mod_reason = reason or "No reason provided."
        err = self._hierarchy_error(guild, moderator, member)
        if err:
            return False, err, {}

        # Pre-mark deduplicator before Discord API call to prevent race condition with gateway event listener
        deduplicator.mark_action(guild.id, member.id, "UNTIMEOUT")
        try:
            await member.timeout(None, reason=f"Timeout lifted by {moderator}: {mod_reason}")
        except discord.Forbidden:
            deduplicator.unmark_action(guild.id, member.id, "UNTIMEOUT")
            return False, "I do not have permissions to remove timeouts.", {}
        except discord.HTTPException as e:
            deduplicator.unmark_action(guild.id, member.id, "UNTIMEOUT")
            return False, f"Failed to remove timeout: {e}", {}

        db = self._db()
        if db:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=member.id,
                moderator_id=moderator.id,
                action_type="UNTIMEOUT",
                reason=mod_reason,
            )

        autolog_embed = discord.Embed(title="Member Timeout Removed", color=COLOR_DEFAULT)
        autolog_embed.set_author(name=f"{member} ({member.id})", icon_url=member.display_avatar.url)
        autolog_embed.add_field(name="Target", value=f"{member.mention} (`{member.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{moderator.mention} (`{moderator.id}`)", inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=member.display_avatar.url)
        await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "timeouts", autolog_embed)

        return True, f"Removed {member.display_name}'s timeout.", {}

    async def unban_user(
        self,
        guild: discord.Guild,
        moderator: Union[discord.Member, discord.User],
        user: discord.User,
        reason: Optional[str] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Unban a user and drop any pending tempban."""
        mod_reason = reason or "No reason provided."

        # Pre-mark deduplicator before Discord API call to prevent race condition with gateway event listener
        deduplicator.mark_action(guild.id, user.id, "UNBAN")
        try:
            await guild.unban(user, reason=f"{mod_reason} (By {moderator})")
        except discord.NotFound:
            deduplicator.unmark_action(guild.id, user.id, "UNBAN")
            return False, "This user is not currently banned.", {}
        except discord.Forbidden:
            deduplicator.unmark_action(guild.id, user.id, "UNBAN")
            return False, "I do not have permissions to unban users.", {}
        except discord.HTTPException as e:
            deduplicator.unmark_action(guild.id, user.id, "UNBAN")
            return False, f"Failed to unban user: {e}", {}

        db = self._db()
        if db:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=user.id,
                moderator_id=moderator.id,
                action_type="UNBAN",
                reason=mod_reason,
            )
            await db.remove_temp_ban(guild.id, user.id)

        autolog_embed = discord.Embed(title="Member Unbanned", color=COLOR_DEFAULT)
        autolog_embed.set_author(name=f"{user} ({user.id})", icon_url=user.display_avatar.url)
        autolog_embed.add_field(name="Target", value=f"{user.mention} (`{user.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{moderator.mention} (`{moderator.id}`)", inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=user.display_avatar.url)
        await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "unbans", autolog_embed)

        return True, f"Unbanned {getattr(user, 'display_name', None) or user}.", {}

    async def warn_member(
        self,
        guild: discord.Guild,
        moderator: Union[discord.Member, discord.User],
        member: discord.Member,
        reason: Optional[str] = None,
        *,
        notify_user: bool = True,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Record a formal warning. info: notified (DM delivered)."""
        mod_reason = reason or "No reason provided."
        err = self._hierarchy_error(guild, moderator, member)
        if err:
            return False, err, {}

        notified = False
        if notify_user:
            notified = await notify_moderated_user(target=member, guild=guild, action="Warned", reason=mod_reason)

        db = self._db()
        if db:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=member.id,
                moderator_id=moderator.id,
                action_type="WARN",
                reason=mod_reason,
            )

        deduplicator.mark_action(guild.id, member.id, "WARN")

        autolog_embed = discord.Embed(title="Member Warned", color=COLOR_DEFAULT)
        autolog_embed.add_field(name="Target", value=f"{member.mention} (`{member.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=moderator.mention, inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=member.display_avatar.url)
        action_view = ModActionLogView(self.bot, guild.id, member.id, action_type="WARN")
        await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "warns", autolog_embed, view=action_view)

        return True, f"Warned {member.display_name}.", {"notified": notified}

    async def set_slowmode(
        self,
        guild: Optional[discord.Guild],
        moderator: Union[discord.Member, discord.User],
        channel: discord.TextChannel,
        seconds: Union[str, int],
        *,
        remove_after: Optional[str] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Set a channel's slowmode ("30s", "5m", 90; 0 turns it off), optionally lifting it after ``remove_after``."""
        label = f"{seconds}s" if isinstance(seconds, int) or str(seconds).strip().isdigit() else str(seconds)
        delay = int(str(seconds).strip()) if str(seconds).strip().isdigit() else parse_duration_seconds(str(seconds))
        if delay is None:
            return False, "Invalid format for `seconds`. Use values like `30s`, `5m`, or `1h`.", {}
        if not 0 <= delay <= 21600:
            return False, "Must be between 0 and 21600 seconds (6 hours).", {}

        remove_after_seconds = None
        if remove_after is not None:
            remove_after_seconds = parse_duration_seconds(remove_after)
            if remove_after_seconds is None:
                return False, "Invalid `remove_after` format. Use values like `30s`, `5m`, or `1h`.", {}

        # Pre-mark deduplicator before Discord API call to prevent race condition with gateway event listener
        if guild:
            deduplicator.mark_action(guild.id, channel.id, "SLOWMODE")
        try:
            await channel.edit(
                slowmode_delay=delay,
                reason=f"Slowmode set by {moderator} ({moderator.id})",
            )
        except (discord.Forbidden, discord.HTTPException) as e:
            if guild:
                deduplicator.unmark_action(guild.id, channel.id, "SLOWMODE")
            if isinstance(e, discord.Forbidden):
                return False, f"I don't have permission to manage {channel.mention}.", {}
            return False, f"Failed to set slowmode: {e}", {}

        msg = (
            f"Slowmode set to **{label}** in {channel.mention}."
            if delay > 0
            else f"Slowmode disabled in {channel.mention}."
        )
        if remove_after_seconds:
            msg += f" Will be automatically removed in **{remove_after}**."

        if guild:
            autolog_embed = discord.Embed(title="Channel Slowmode Updated", color=COLOR_DEFAULT)
            autolog_embed.add_field(name="Channel", value=channel.mention, inline=True)
            autolog_embed.add_field(name="Moderator", value=moderator.mention, inline=True)
            autolog_embed.add_field(name="New Delay", value=f"`{delay}s`" if delay > 0 else "`Disabled (0s)`", inline=True)
            if remove_after:
                autolog_embed.add_field(name="Auto-Removal In", value=f"`{remove_after}`", inline=True)
            await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "slowmode", autolog_embed)

        if remove_after_seconds:
            async def _remove() -> None:
                await asyncio.sleep(remove_after_seconds)
                if guild:
                    deduplicator.mark_action(guild.id, channel.id, "SLOWMODE")
                try:
                    await channel.edit(
                        slowmode_delay=0,
                        reason=f"Slowmode auto-removed (originally set by {moderator})",
                    )
                    await channel.send(f"Slowmode in {channel.mention} has been automatically removed.")
                    if guild:
                        auto_rm_embed = discord.Embed(
                            title="Channel Slowmode Auto-Removed",
                            description=f"Temporary slowmode duration expired in {channel.mention}. Delay reset to 0s.",
                            color=COLOR_DEFAULT,
                        )
                        await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "slowmode", auto_rm_embed)
                except (discord.Forbidden, discord.HTTPException):
                    if guild:
                        deduplicator.unmark_action(guild.id, channel.id, "SLOWMODE")

            asyncio.create_task(_remove())

        return True, msg, {"delay": delay}

    @staticmethod
    def nuke_blocker(guild: discord.Guild, channel: Any) -> Optional[str]:
        """Why Dexel can't nuke ``channel`` (bot permissions, Community channels), or None."""
        if not isinstance(channel, discord.TextChannel):
            return "Target must be a server text channel."
        if not guild.me.guild_permissions.manage_channels:
            return "I do not have the `Manage Channels` permission required to clone and delete channels."
        if not channel.permissions_for(guild.me).manage_channels:
            return f"I do not have permission to manage {channel.mention}."
        if channel in protected_channels(guild):
            return (
                f"Cannot nuke {channel.mention}: Discord requires this channel for Community servers (Rules / Updates). "
                "Reassign the channel in Server Settings first before resetting it."
            )
        return None

    async def nuke_channel(
        self,
        guild: discord.Guild,
        moderator: discord.Member,
        channel: discord.TextChannel,
        reason: Optional[str] = None,
        *,
        preserve_pins: bool = False,
    ) -> Tuple[bool, str, Optional[discord.TextChannel]]:
        """Clone ``channel``, delete the original and move Dexel's references over. Returns the new channel."""
        mod_reason = reason or "No reason provided."
        blocker = self.nuke_blocker(guild, channel)
        if blocker:
            return False, blocker, None

        # 1. Fetch pinned messages if preserve_pins is True
        pinned_messages = []
        if preserve_pins:
            try:
                pinned_messages = await channel.pins()
            except (discord.Forbidden, discord.HTTPException):
                pass

        # 2. Record channel position & parameters
        orig_name = channel.name
        orig_position = channel.position
        orig_id = channel.id
        is_system_channel = bool(guild.system_channel and guild.system_channel.id == orig_id)

        audit_reason = f"Channel Nuked by {moderator} ({moderator.id}): {mod_reason}"

        # Pre-mark deduplicator before deletion to prevent race condition unbinding autolog or spamming logs
        deduplicator.mark_action(guild.id, orig_id, "NUKE")

        try:
            # 3. Clone the channel
            new_channel = await channel.clone(name=orig_name, reason=audit_reason)
            deduplicator.mark_action(guild.id, new_channel.id, "NUKE_CREATE")

            # Ensure position is preserved
            try:
                await new_channel.edit(position=orig_position, reason=audit_reason)
            except (discord.Forbidden, discord.HTTPException):
                pass

            # 4. Delete the original channel
            try:
                await channel.delete(reason=audit_reason)
            except (discord.Forbidden, discord.HTTPException) as e:
                try:
                    await new_channel.delete(reason="Cleanup: failed to delete original channel during nuke")
                except Exception:
                    pass
                return False, f"Failed to delete original channel: {e}", None

        except (discord.Forbidden, discord.HTTPException) as e:
            return False, f"Failed to clone/nuke channel: {e}", None

        # Restore system channel assignment if nuked channel was the system channel
        if is_system_channel and guild.me.guild_permissions.manage_guild:
            try:
                await guild.edit(system_channel=new_channel, reason=f"Restored system channel after nuke by {moderator}")
            except Exception as e:
                logger.warning(f"Failed to restore system_channel in guild {guild.id}: {e}")

        # 5. Repost pinned messages if requested
        if preserve_pins and pinned_messages:
            for pin_msg in reversed(pinned_messages[:50]):
                try:
                    if pin_msg.content:
                        desc = pin_msg.content[:4000]
                    elif pin_msg.embeds and (pin_msg.embeds[0].description or pin_msg.embeds[0].title):
                        fe = pin_msg.embeds[0]
                        desc = f"**{fe.title}**\n\n{fe.description or ''}"[:4000] if fe.title else (fe.description or "")[:4000]
                    else:
                        desc = "*No text content*"

                    # Keeps the original creation date: the pinned message itself is destroyed by the nuke.
                    embed = discord.Embed(
                        description=desc,
                        color=COLOR_DEFAULT,
                        timestamp=pin_msg.created_at,
                    )
                    embed.set_author(
                        name=f"Pinned Message by {pin_msg.author.display_name}",
                        icon_url=pin_msg.author.display_avatar.url,
                    )
                    if pin_msg.attachments:
                        embed.set_image(url=pin_msg.attachments[0].url)
                    reposted = await new_channel.send(embed=embed)
                    await reposted.pin(reason="Preserved pinned message from channel nuke")
                    await asyncio.sleep(1.0)
                except (discord.Forbidden, discord.HTTPException):
                    pass

        # 6. Post landing banner / embed in new channel
        try:
            embed = discord.Embed(
                title="💣 Channel Nuked",
                description=f"This channel was nuked and cleanly re-created by {moderator.mention}.",
                color=COLOR_DEFAULT,
            )
            embed.add_field(name="Moderator", value=moderator.mention, inline=True)
            embed.add_field(name="Action", value="Channel Reset (Nuke)", inline=True)
            if preserve_pins:
                embed.add_field(name="Pins Preserved", value=f"`{len(pinned_messages)}` message(s)", inline=True)
            embed.add_field(name="Reason", value=mod_reason, inline=False)
            embed.set_image(url="https://media.tenor.com/2s46zFz9NrwAAAAC/explosion-boom.gif")
            await new_channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass

        # 7. Record in Database mod_logs and remap channel references
        db = self._db()
        if db:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=new_channel.id,
                moderator_id=moderator.id,
                action_type="NUKE",
                reason=mod_reason,
            )
            remapped = await db.remap_channel_id(guild.id, orig_id, new_channel.id)
            if remapped:
                if "autolog" in remapped:
                    AutoLogDispatcher.invalidate_config_cache(guild.id)
                if "starboard" in remapped:
                    sb_cog = self.bot.get_cog("starboard")
                    if sb_cog and hasattr(sb_cog, "invalidate_config_cache"):
                        sb_cog.invalidate_config_cache(guild.id)
                if "ai" in remapped:
                    try:
                        from utils.ai_cache import ai_cache
                        ai_cache.invalidate_ai_config(guild.id)
                    except Exception:
                        pass
                if "activity" in remapped:
                    try:
                        from utils.activity_cache import activity_cache
                        if guild.id in activity_cache.guild_settings:
                            activity_cache.guild_settings[guild.id]["dedicated_channel_id"] = new_channel.id
                    except Exception:
                        pass

        # 8. Dispatch to AutoLog
        autolog_embed = discord.Embed(title="Channel Nuked", color=COLOR_DEFAULT)
        autolog_embed.add_field(name="Channel", value=f"{new_channel.mention} (`#{orig_name}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{moderator.mention} (`{moderator.id}`)", inline=True)
        autolog_embed.add_field(name="Old Channel ID", value=f"`{orig_id}`", inline=True)
        autolog_embed.add_field(name="New Channel ID", value=f"`{new_channel.id}`", inline=True)
        if preserve_pins:
            autolog_embed.add_field(name="Pins Preserved", value=f"`{len(pinned_messages)}`", inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=moderator.display_avatar.url)
        await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "channel_updates", autolog_embed)

        return True, f"Nuked #{orig_name} and recreated it empty.", new_channel

    async def get_mod_logs(
        self,
        guild: discord.Guild,
        user_id: Optional[int] = None,
        limit: int = 15,
    ) -> Tuple[bool, str, List[Any]]:
        """Newest mod-log rows for a user, or for the whole server when ``user_id`` is None."""
        db = self._db()
        if not db:
            return False, "Database connection unavailable.", []
        logs = await db.get_mod_logs(guild_id=guild.id, target_id=user_id, limit=limit)
        return True, "", list(logs or [])

    # ------------------------------------------------------------------------------------------ commands

    # --- BAN COMMAND ---
    @app_commands.command(name="ban", description="Ban a user from the server with optional tempban duration.")
    @command_cooldown(1, 2.0)
    @require_perm(MODULE, "ban")
    @require_bot_in_guild()
    @app_commands.describe(
        user="Target user or member (by mention or user ID)",
        delete_message_history="Time window of messages to delete (e.g. 1h, 1d, 7d)",
        reason="Reason for the ban",
        duration="Temporary ban duration (e.g. 30m, 2h, 7d)",
        notify_user="Direct message the user before banning (default: True)",
        silent="Only show the ban response to you (default: False)",
    )
    async def ban(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        delete_message_history: Optional[str] = None,
        reason: Optional[app_commands.Range[str, 1, 512]] = None,
        duration: Optional[str] = None,
        notify_user: bool = True,
        silent: bool = False,
    ) -> None:
        if not interaction.guild or not interaction.guild.me:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=silent)

        mod_reason = reason or "No reason provided."
        ok, message, info = await self.ban_member(
            interaction.guild,
            interaction.user,
            user,
            reason,
            delete_message_history=delete_message_history,
            duration=duration,
            notify_user=notify_user,
        )
        if not ok:
            await interaction.followup.send(message, ephemeral=True)
            return
        dm_sent = info["dm_sent"]

        # Response View for caller
        fields = [
            ("Target", f"{user.mention} (`{user.id}`)", True),
            ("Moderator", interaction.user.mention, True),
            ("Type", f"Temporary ({duration})" if duration else "Permanent", True),
        ]
        if delete_message_history:
            fields.append(("Message Deletion", delete_message_history, True))
        fields.append((
            "DM Notification",
            "Sent" if dm_sent else ("Disabled" if not notify_user else "Failed (Blocked)"),
            True,
        ))
        fields.append(("Reason", mod_reason, False))

        view = create_v2_card_view(
            title="User Banned",
            fields=fields,
            thumbnail_url=user.display_avatar.url,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view, ephemeral=silent)

    # --- KICK COMMAND ---
    @app_commands.command(name="kick", description="Kick a member from the server.")
    @command_cooldown(1, 2.0)
    @require_perm(MODULE, "kick")
    @require_bot_in_guild()
    @app_commands.describe(
        user="Target member to kick",
        reason="Reason for the kick",
        notify_user="Direct message the user before kicking (default: True)",
        silent="Only show the kick response to you (default: False)",
    )
    async def kick(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        reason: Optional[app_commands.Range[str, 1, 512]] = None,
        notify_user: bool = True,
        silent: bool = False,
    ) -> None:
        if not interaction.guild or not interaction.guild.me:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=silent)

        mod_reason = reason or "No reason provided."
        ok, message, info = await self.kick_member(interaction.guild, interaction.user, user, reason, notify_user=notify_user)
        if not ok:
            await interaction.followup.send(message, ephemeral=True)
            return
        dm_sent = info["dm_sent"]

        fields = [
            ("Target", f"{user.mention} (`{user.id}`)", True),
            ("Moderator", interaction.user.mention, True),
        ]
        fields.append((
            "DM Notification",
            "Sent" if dm_sent else ("Disabled" if not notify_user else "Failed (Blocked)"),
            True,
        ))
        fields.append(("Reason", mod_reason, False))

        view = create_v2_card_view(
            title="User Kicked",
            fields=fields,
            thumbnail_url=user.display_avatar.url,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view, ephemeral=silent)

    # --- TIMEOUT COMMAND ---
    @app_commands.command(name="timeout", description="Timeout a member for a specified duration or remove timeout.")
    @command_cooldown(1, 2.0)
    @require_perm(MODULE, "timeout")
    @require_bot_in_guild()
    @app_commands.describe(
        user="Target member to timeout",
        duration="Timeout duration (e.g. 5m, 1h, 1d, 7d, 28d) or '0s'/'remove' to lift",
        reason="Reason for the timeout",
        notify_user="Direct message the user before timeout (default: True)",
        silent="Only show response to you (default: False)",
    )
    async def timeout(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        duration: str,
        reason: Optional[app_commands.Range[str, 1, 512]] = None,
        notify_user: bool = True,
        silent: bool = False,
    ) -> None:
        if not interaction.guild or not interaction.guild.me:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=silent)

        mod_reason = reason or "No reason provided."
        ok, message, info = await self.timeout_member(
            interaction.guild, interaction.user, user, duration, reason, notify_user=notify_user
        )
        if not ok:
            await interaction.followup.send(message, ephemeral=True)
            return

        if info.get("lifted"):
            fields = [
                ("Target", f"{user.mention} (`{user.id}`)", True),
                ("Moderator", interaction.user.mention, True),
                ("Reason", mod_reason, False),
            ]
            title = "Timeout Removed"
        else:
            dm_sent = info["dm_sent"]
            fields = [
                ("Target", f"{user.mention} (`{user.id}`)", True),
                ("Moderator", interaction.user.mention, True),
                ("Duration", duration, True),
                ("DM Notification", "Sent" if dm_sent else ("Disabled" if not notify_user else "Failed (Blocked)"), True),
                ("Reason", mod_reason, False),
            ]
            title = "User Timed Out"

        view = create_v2_card_view(
            title=title,
            fields=fields,
            thumbnail_url=user.display_avatar.url,
            accent_color=COLOR_DEFAULT,
        )
        sent_msg = await interaction.followup.send(view=view, ephemeral=silent)
        if sent_msg:
            interaction.extras["response_message"] = sent_msg

    # --- UNBAN COMMAND ---
    @app_commands.command(name="unban", description="Unban a user from the server.")
    @command_cooldown(1, 2.0)
    @require_perm(MODULE, "unban")
    @require_bot_in_guild()
    @app_commands.describe(
        user="Target user to unban (by mention or user ID)",
        reason="Reason for the unban",
    )
    async def unban(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        reason: Optional[app_commands.Range[str, 1, 512]] = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer()

        mod_reason = reason or "No reason provided."
        ok, message, _ = await self.unban_user(interaction.guild, interaction.user, user, reason)
        if not ok:
            await interaction.followup.send(message, ephemeral=True)
            return

        view = create_v2_card_view(
            title="User Unbanned",
            fields=[
                ("Target", f"{user.mention} (`{user.id}`)", True),
                ("Moderator", interaction.user.mention, True),
                ("Reason", mod_reason, False),
            ],
            thumbnail_url=user.display_avatar.url,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view)

    # --- UNTIMEOUT COMMAND ---
    @app_commands.command(name="untimeout", description="Remove timeout from a server member.")
    @command_cooldown(1, 2.0)
    @require_perm(MODULE, "untimeout")
    @require_bot_in_guild()
    @app_commands.describe(
        user="Target member to remove timeout from",
        reason="Reason for lifting the timeout",
    )
    async def untimeout(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        reason: Optional[app_commands.Range[str, 1, 512]] = None,
    ) -> None:
        if not interaction.guild or not interaction.guild.me:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer()
        mod_reason = reason or "No reason provided."

        ok, message, _ = await self.untimeout_member(interaction.guild, interaction.user, user, reason)
        if not ok:
            await interaction.followup.send(message, ephemeral=True)
            return

        view = create_v2_card_view(
            title="Timeout Removed",
            fields=[
                ("Target", f"{user.mention} (`{user.id}`)", True),
                ("Moderator", interaction.user.mention, True),
                ("Reason", mod_reason, False),
            ],
            thumbnail_url=user.display_avatar.url,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view)

    # --- SLOWMODE COMMAND (Consolidated into Moderation Cog) ---
    @app_commands.command(name="slowmode", description="Set or view channel slowmode delay")
    @command_cooldown(1, 2.0)
    @require_perm(MODULE, "slowmode")
    @require_bot_in_guild()
    @app_commands.describe(
        seconds="Slowmode delay (e.g. 30s, 5m, 1h) or 0s to disable",
        channel="Target channel (defaults to current channel)",
        remove_after="Auto-remove slowmode after this duration (e.g. 10m, 1h)",
    )
    async def slowmode(
        self,
        interaction: discord.Interaction,
        seconds: Optional[str] = None,
        channel: Optional[discord.TextChannel] = None,
        remove_after: Optional[str] = None,
    ) -> None:
        await interaction.response.defer()
        target = channel or (interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None)

        if not target:
            await interaction.followup.send("Target text channel not found.", ephemeral=True)
            return

        # View mode
        if seconds is None:
            delay = target.slowmode_delay
            msg = (
                f"{target.mention} has no slowmode."
                if delay == 0
                else f"{target.mention} slowmode is **{delay}s**."
            )
            await interaction.followup.send(msg)
            return

        ok, message, _ = await self.set_slowmode(
            interaction.guild, interaction.user, target, seconds, remove_after=remove_after
        )
        if not ok:
            await interaction.followup.send(message, ephemeral=True)
            return
        await interaction.followup.send(message)

    # --- WARN COMMAND ---
    @app_commands.command(name="warn", description="Issue a formal warning to a server member.")
    @command_cooldown(1, 2.0)
    @require_perm(MODULE, "warn")
    @require_bot_in_guild()
    @app_commands.describe(
        user="Target member to warn",
        reason="Reason for the warning",
        notify_user="Direct message the user about the warning (default: True)",
        silent="Only show response to you (default: False)",
    )
    async def warn(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        reason: Optional[app_commands.Range[str, 1, 512]] = None,
        notify_user: bool = True,
        silent: bool = False,
    ) -> None:
        if not interaction.guild or not interaction.guild.me:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=silent)
        mod_reason = reason or "No reason provided."

        ok, message, info = await self.warn_member(interaction.guild, interaction.user, user, reason, notify_user=notify_user)
        if not ok:
            await interaction.followup.send(message, ephemeral=True)
            return

        view = create_v2_card_view(
            title="Member Warned",
            fields=[
                ("Target", f"{user.mention} (`{user.id}`)", True),
                ("Moderator", interaction.user.mention, True),
                ("DM Delivery", "Delivered" if info["notified"] else "Failed / Skipped", True),
                ("Reason", mod_reason, False),
            ],
            thumbnail_url=user.display_avatar.url,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view, ephemeral=silent)

    # --- NUKE COMMAND ---
    @app_commands.command(name="nuke", description="Clone and re-create a channel to completely wipe all messages.")
    @command_cooldown(1, 10.0)
    @require_perm(MODULE, "nuke")
    @require_bot_in_guild()
    @app_commands.describe(
        channel="Target text channel to nuke (defaults to current channel)",
        reason="Reason for nuking the channel",
        preserve_pins="Whether to preserve and re-post pinned messages (default: False)",
    )
    async def nuke(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        reason: Optional[app_commands.Range[str, 1, 512]] = None,
        preserve_pins: bool = False,
    ) -> None:
        if not interaction.guild or not interaction.guild.me:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        target = channel or (interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None)
        if not target or not isinstance(target, discord.TextChannel):
            await interaction.response.send_message(
                "Target must be a server text channel.", ephemeral=True
            )
            return

        if not interaction.guild.me.guild_permissions.manage_channels:
            await interaction.response.send_message(
                "I do not have the `Manage Channels` permission required to clone and delete channels.",
                ephemeral=True,
            )
            return

        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("You must be a server member to use this command.", ephemeral=True)
            return

        # Check moderator channel management permission in target channel specifically
        allowed, _ = perm_check(interaction.user, MODULE, "commands", "nuke", channel=target)
        if not allowed:
            await interaction.response.send_message(
                f"You do not have permission to manage {target.mention}.",
                ephemeral=True,
            )
            return

        bot_perms = target.permissions_for(interaction.guild.me)
        if not bot_perms.manage_channels:
            await interaction.response.send_message(
                f"I do not have permission to manage {target.mention}.",
                ephemeral=True,
            )
            return

        # Check Community protected channels that Discord prohibits deleting
        if target in protected_channels(interaction.guild):
            await interaction.response.send_message(
                f"Cannot nuke {target.mention}: Discord requires this channel for Community servers (Rules / Updates). "
                "Reassign the channel in Server Settings first before resetting it.",
                ephemeral=True,
            )
            return

        confirm_view = NukeConfirmView(
            bot=self.bot,
            moderator=interaction.user,
            target_channel=target,
            reason=reason,
            preserve_pins=preserve_pins,
            cog=self,
        )
        await interaction.response.send_message(
            view=confirm_view,
            ephemeral=(target.id != interaction.channel_id),
        )
        try:
            confirm_view.message = await interaction.original_response()
        except Exception:
            pass

    # --- MODLOGS COMMAND ---
    @app_commands.command(name="modlogs", description="View moderation logs for a user or recent server actions.")
    @command_cooldown(1, 2.0)
    @require_perm(MODULE, "modlogs")
    @require_bot_in_guild()
    @app_commands.describe(user="User to view moderation history for (optional)")
    async def modlogs(
        self,
        interaction: discord.Interaction,
        user: Optional[discord.User] = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer()

        ok, message, logs = await self.get_mod_logs(interaction.guild, user.id if user else None)
        if not ok:
            await interaction.followup.send(message, ephemeral=True)
            return

        if not logs:
            desc = f"No moderation history found for {user.mention}." if user else "No recent moderation actions recorded for this server."
            view = create_v2_card_view(
                title="Moderation Logs",
                description=desc,
                accent_color=COLOR_DEFAULT,
            )
            await interaction.followup.send(view=view)
            return

        title = f"Moderation Logs — {user.display_name if user else interaction.guild.name}"

        badge_map = {
            "BAN": "Ban",
            "TEMPBAN": "Tempban",
            "UNBAN": "Unban",
            "KICK": "Kick",
            "TIMEOUT": "Timeout",
            "UNTIMEOUT": "Untimeout",
            "WARN": "Warning",
            "NUKE": "Channel Nuke",
        }

        description_lines = []
        current_len = 0
        for entry in logs:
            action_badge = badge_map.get(entry["action_type"], entry["action_type"])
            created_ts = int(entry["created_at"].timestamp())
            target_str = f"<@{entry['target_id']}>" if not user else ""
            mod_str = f"<@{entry['moderator_id']}>"
            reason_str = entry["reason"] or "No reason provided"
            if interaction.guild_id:
                try:
                    from utils.censor import get_cached_censor_mode, censor_text
                    c_mode = get_cached_censor_mode(interaction.guild_id)
                    if c_mode != "off":
                        reason_str = censor_text(reason_str, mode=c_mode)
                except Exception:
                    pass
            if len(reason_str) > 150:
                reason_str = reason_str[:147] + "..."

            line = f"**{action_badge}** {target_str} by {mod_str} (<t:{created_ts}:R>)\n{EMOJI_REPLY} *Reason:* {reason_str}"
            if current_len + len(line) + 2 > 3800:
                description_lines.append("... *Additional older logs truncated*")
                break
            description_lines.append(line)
            current_len += len(line) + 2

        view = create_v2_card_view(
            title=title,
            description="\n\n".join(description_lines),
            thumbnail_url=user.display_avatar.url if user else None,
            footer=f"Showing top {len(logs)} records",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Moderation(bot))