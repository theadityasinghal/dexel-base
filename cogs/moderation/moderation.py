import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Optional, Union

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.autolog_dispatcher import AutoLogDispatcher, ModActionLogView, deduplicator
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.ui import (
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_view,
    create_v2_card_container,
)


def parse_duration_seconds(duration_str: str) -> Optional[int]:
    """Parse duration strings like 30s, 15m, 2h, 1d, 7d, 2w into seconds."""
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
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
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
                f"• All messages and attachments will be **permanently wiped**.\n"
                f"• The channel will be re-created with identical permissions, topic, and category.\n"
                f"• Pinned messages will be **{'preserved & reposted' if self.preserve_pins else 'deleted'}**.\n"
                f"• This action **cannot** be undone."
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
        self.confirmed = True
        self.stop()

        guild = self.target_channel.guild
        if not guild or not guild.me.guild_permissions.manage_channels:
            await interaction.response.send_message(
                "I do not have permission (`Manage Channels`) to nuke this channel.",
                ephemeral=True,
            )
            return

        # Defer the interaction update
        try:
            await interaction.response.defer(ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            pass

        # 1. Fetch pinned messages if preserve_pins is True
        pinned_messages = []
        if self.preserve_pins:
            try:
                pinned_messages = await self.target_channel.pins()
            except (discord.Forbidden, discord.HTTPException):
                pass

        # 2. Record channel position & parameters
        orig_name = self.target_channel.name
        orig_position = self.target_channel.position
        orig_id = self.target_channel.id

        audit_reason = f"Channel Nuked by {self.moderator} ({self.moderator.id}): {self.reason}"

        try:
            # 3. Clone the channel
            new_channel = await self.target_channel.clone(
                name=orig_name,
                reason=audit_reason,
            )
            # Ensure position is preserved
            try:
                await new_channel.edit(position=orig_position, reason=audit_reason)
            except (discord.Forbidden, discord.HTTPException):
                pass

            # 4. Delete the original channel
            try:
                await self.target_channel.delete(reason=audit_reason)
            except (discord.Forbidden, discord.HTTPException) as e:
                await new_channel.delete(reason="Cleanup: failed to delete original channel during nuke")
                try:
                    await interaction.followup.send(f"Failed to delete original channel: {e}", ephemeral=True)
                except Exception:
                    pass
                return

        except (discord.Forbidden, discord.HTTPException) as e:
            try:
                await interaction.followup.send(f"Failed to clone/nuke channel: {e}", ephemeral=True)
            except Exception:
                pass
            return

        # 5. Repost pinned messages if requested
        if self.preserve_pins and pinned_messages:
            for pin_msg in reversed(pinned_messages):
                try:
                    embed = discord.Embed(
                        description=pin_msg.content or "*No text content*",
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
                except (discord.Forbidden, discord.HTTPException):
                    pass

        # 6. Post landing banner / embed in new channel
        try:
            embed = discord.Embed(
                title="💣 Channel Nuked",
                description=f"This channel was nuked and cleanly re-created by {self.moderator.mention}.",
                color=COLOR_DEFAULT,
            )
            embed.add_field(name="Moderator", value=self.moderator.mention, inline=True)
            embed.add_field(name="Action", value="Channel Reset (Nuke)", inline=True)
            if self.preserve_pins:
                embed.add_field(name="Pins Preserved", value=f"`{len(pinned_messages)}` message(s)", inline=True)
            embed.add_field(name="Reason", value=self.reason, inline=False)
            embed.set_image(url="https://media.giphy.com/media/HhTXt43pk1I1W/giphy.gif")
            await new_channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass

        # 7. Record in Database mod_logs
        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=new_channel.id,
                moderator_id=self.moderator.id,
                action_type="NUKE",
                reason=self.reason,
            )

        deduplicator.mark_action(guild.id, new_channel.id, "NUKE")

        # 8. Dispatch to AutoLog
        autolog_embed = discord.Embed(
            title="Channel Nuked",
            color=COLOR_DEFAULT,
        )
        autolog_embed.add_field(name="Channel", value=f"{new_channel.mention} (`#{orig_name}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{self.moderator.mention} (`{self.moderator.id}`)", inline=True)
        autolog_embed.add_field(name="Old Channel ID", value=f"`{orig_id}`", inline=True)
        autolog_embed.add_field(name="New Channel ID", value=f"`{new_channel.id}`", inline=True)
        if self.preserve_pins:
            autolog_embed.add_field(name="Pins Preserved", value=f"`{len(pinned_messages)}`", inline=True)
        autolog_embed.add_field(name="Reason", value=self.reason, inline=False)
        autolog_embed.set_thumbnail(url=self.moderator.display_avatar.url)

        await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "channel_updates", autolog_embed)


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
                if guild:
                    try:
                        user_obj = discord.Object(id=user_id)
                        await guild.unban(user_obj, reason="Tempban duration expired (Automatic Unban)")
                        await db.add_mod_log(
                            guild_id=guild_id,
                            target_id=user_id,
                            moderator_id=self.bot.user.id if self.bot.user else 0,
                            action_type="UNBAN",
                            reason="Tempban duration expired (Automatic Unban)",
                        )
                        deduplicator.mark_action(guild_id, user_id, "UNBAN")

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
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        pass
                await db.remove_temp_ban(guild_id, user_id)
        except Exception as e:
            print(f"[Moderation] Error in check_temp_bans loop: {e}")

    @check_temp_bans.before_loop
    async def before_check_temp_bans(self) -> None:
        await self.bot.wait_until_ready()

    # --- BAN COMMAND ---
    @app_commands.command(name="ban", description="Ban a user from the server with optional tempban duration.")
    @command_cooldown(1, 2.0)
    @app_commands.checks.has_permissions(ban_members=True)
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
        reason: Optional[str] = None,
        duration: Optional[str] = None,
        notify_user: bool = True,
        silent: bool = False,
    ) -> None:
        if not interaction.guild or not interaction.guild.me:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=silent)

        mod_reason = reason or "No reason provided."
        delete_seconds = 0
        if delete_message_history:
            parsed_del = parse_duration_seconds(delete_message_history)
            if parsed_del is None:
                await interaction.followup.send(
                    "Invalid `delete_message_history` format. Use values like `30m`, `2h`, `1d`, `7d`.",
                    ephemeral=True,
                )
                return
            if parsed_del > 604800:
                await interaction.followup.send(
                    "`delete_message_history` cannot exceed 7 days (7d).", ephemeral=True
                )
                return
            delete_seconds = parsed_del

        tempban_seconds = None
        unban_at = None
        if duration:
            tempban_seconds = parse_duration_seconds(duration)
            if tempban_seconds is None or tempban_seconds <= 0:
                await interaction.followup.send(
                    "Invalid `duration` format. Use values like `30m`, `2h`, `7d`.", ephemeral=True
                )
                return
            unban_at = datetime.now(timezone.utc) + timedelta(seconds=tempban_seconds)

        # Hierarchy check if member is in guild
        member = interaction.guild.get_member(user.id)
        if member and isinstance(interaction.user, discord.Member):
            err = check_hierarchy(interaction.user, member, interaction.guild.me)
            if err:
                await interaction.followup.send(err, ephemeral=True)
                return

        dm_sent = False
        if notify_user:
            action_label = "Temporarily Banned" if duration else "Banned"
            dm_sent = await notify_moderated_user(
                target=user,
                guild=interaction.guild,
                action=action_label,
                reason=mod_reason,
                duration=duration,
            )

        try:
            await interaction.guild.ban(
                user,
                reason=f"{mod_reason} (By {interaction.user})",
                delete_message_seconds=delete_seconds,
            )
        except discord.Forbidden:
            await interaction.followup.send("I do not have permissions to ban this user.", ephemeral=True)
            return
        except discord.HTTPException as e:
            await interaction.followup.send(f"Failed to ban user: {e}", ephemeral=True)
            return

        db = getattr(self.bot, "db_manager", None)
        if db:
            action_type = "TEMPBAN" if duration else "BAN"
            await db.add_mod_log(
                guild_id=interaction.guild.id,
                target_id=user.id,
                moderator_id=interaction.user.id,
                action_type=action_type,
                reason=mod_reason,
                duration_seconds=tempban_seconds,
            )
            if duration and unban_at:
                await db.add_temp_ban(
                    guild_id=interaction.guild.id,
                    user_id=user.id,
                    unban_at=unban_at,
                )

        deduplicator.mark_action(interaction.guild.id, user.id, "BAN")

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

        # Dispatch Rich Mod Action Card to AutoLog channel
        autolog_embed = discord.Embed(
            title=f"Member Banned {'(Temporary)' if duration else '(Permanent)'}",
            color=COLOR_DEFAULT,
        )
        autolog_embed.set_author(name=f"{user} ({user.id})", icon_url=user.display_avatar.url)
        autolog_embed.add_field(name="Target", value=f"{user.mention} (`{user.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{interaction.user.mention} (`{interaction.user.id}`)", inline=True)
        if duration and unban_at:
            autolog_embed.add_field(name="Duration", value=f"`{duration}` (Expires <t:{int(unban_at.timestamp())}:R>)", inline=True)
        if delete_message_history:
            autolog_embed.add_field(name="Purged Messages", value=f"`{delete_message_history}`", inline=True)
        autolog_embed.add_field(name="DM Status", value="Sent" if dm_sent else ("Disabled" if not notify_user else "Blocked"), inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=user.display_avatar.url)

        action_view = ModActionLogView(self.bot, interaction.guild.id, user.id, action_type="TEMPBAN" if duration else "BAN")
        await AutoLogDispatcher.dispatch(self.bot, interaction.guild, "moderation", "bans", autolog_embed, view=action_view)

    # --- KICK COMMAND ---
    @app_commands.command(name="kick", description="Kick a member from the server with optional recent message purge.")
    @command_cooldown(1, 2.0)
    @app_commands.checks.has_permissions(kick_members=True)
    @require_bot_in_guild()
    @app_commands.describe(
        user="Target member to kick",
        delete_message_history="Time window of recent messages in this channel to purge (e.g. 30m, 1h)",
        reason="Reason for the kick",
        notify_user="Direct message the user before kicking (default: True)",
        silent="Only show the kick response to you (default: False)",
    )
    async def kick(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        delete_message_history: Optional[str] = None,
        reason: Optional[str] = None,
        notify_user: bool = True,
        silent: bool = False,
    ) -> None:
        if not interaction.guild or not interaction.guild.me:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=silent)

        mod_reason = reason or "No reason provided."

        if isinstance(interaction.user, discord.Member):
            err = check_hierarchy(interaction.user, user, interaction.guild.me)
            if err:
                await interaction.followup.send(err, ephemeral=True)
                return

        purged_count = 0
        if delete_message_history and isinstance(interaction.channel, discord.TextChannel):
            parsed_del = parse_duration_seconds(delete_message_history)
            if parsed_del is None:
                await interaction.followup.send(
                    "Invalid `delete_message_history` format. Use values like `30m`, `2h`, `1d`.",
                    ephemeral=True,
                )
                return
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=parsed_del)
            to_delete = []
            async for msg in interaction.channel.history(limit=100):
                if msg.author.id == user.id and msg.created_at >= cutoff:
                    to_delete.append(msg)
            if to_delete:
                try:
                    await interaction.channel.delete_messages(to_delete)
                    purged_count = len(to_delete)
                except (discord.Forbidden, discord.HTTPException):
                    pass

        dm_sent = False
        if notify_user:
            dm_sent = await notify_moderated_user(
                target=user,
                guild=interaction.guild,
                action="Kicked",
                reason=mod_reason,
            )

        try:
            await user.kick(reason=f"{mod_reason} (By {interaction.user})")
        except discord.Forbidden:
            await interaction.followup.send("I do not have permissions to kick this user.", ephemeral=True)
            return
        except discord.HTTPException as e:
            await interaction.followup.send(f"Failed to kick user: {e}", ephemeral=True)
            return

        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_mod_log(
                guild_id=interaction.guild.id,
                target_id=user.id,
                moderator_id=interaction.user.id,
                action_type="KICK",
                reason=mod_reason,
            )

        deduplicator.mark_action(interaction.guild.id, user.id, "KICK")

        fields = [
            ("Target", f"{user.mention} (`{user.id}`)", True),
            ("Moderator", interaction.user.mention, True),
        ]
        if delete_message_history:
            fields.append(("Messages Purged", f"{purged_count} ({delete_message_history})", True))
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

        # Dispatch to AutoLog
        autolog_embed = discord.Embed(
            title="Member Kicked",
            color=COLOR_DEFAULT,
        )
        autolog_embed.set_author(name=f"{user} ({user.id})", icon_url=user.display_avatar.url)
        autolog_embed.add_field(name="Target", value=f"{user.mention} (`{user.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{interaction.user.mention} (`{interaction.user.id}`)", inline=True)
        if delete_message_history:
            autolog_embed.add_field(name="Purged Messages", value=f"`{purged_count}` ({delete_message_history})", inline=True)
        autolog_embed.add_field(name="DM Status", value="Sent" if dm_sent else ("Disabled" if not notify_user else "Blocked"), inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=user.display_avatar.url)

        action_view = ModActionLogView(self.bot, interaction.guild.id, user.id, action_type="KICK")
        await AutoLogDispatcher.dispatch(self.bot, interaction.guild, "moderation", "kicks", autolog_embed, view=action_view)

    # --- TIMEOUT COMMAND ---
    @app_commands.command(name="timeout", description="Timeout a member for a specified duration or remove timeout.")
    @command_cooldown(1, 2.0)
    @app_commands.checks.has_permissions(moderate_members=True)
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
        reason: Optional[str] = None,
        notify_user: bool = True,
        silent: bool = False,
    ) -> None:
        if not interaction.guild or not interaction.guild.me:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=silent)

        mod_reason = reason or "No reason provided."

        if isinstance(interaction.user, discord.Member):
            err = check_hierarchy(interaction.user, user, interaction.guild.me)
            if err:
                await interaction.followup.send(err, ephemeral=True)
                return

        # Lift timeout case
        if duration.strip().lower() in ("0", "0s", "remove", "untimeout"):
            try:
                await user.timeout(None, reason=f"Timeout lifted by {interaction.user}: {mod_reason}")
            except discord.Forbidden:
                await interaction.followup.send("I do not have permissions to remove timeout.", ephemeral=True)
                return

            db = getattr(self.bot, "db_manager", None)
            if db:
                await db.add_mod_log(
                    guild_id=interaction.guild.id,
                    target_id=user.id,
                    moderator_id=interaction.user.id,
                    action_type="UNTIMEOUT",
                    reason=mod_reason,
                )

            deduplicator.mark_action(interaction.guild.id, user.id, "UNTIMEOUT")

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
            await interaction.followup.send(view=view, ephemeral=silent)

            # Dispatch to AutoLog
            autolog_embed = discord.Embed(
                title="Member Timeout Removed",
                color=COLOR_DEFAULT,
            )
            autolog_embed.set_author(name=f"{user} ({user.id})", icon_url=user.display_avatar.url)
            autolog_embed.add_field(name="Target", value=f"{user.mention} (`{user.id}`)", inline=True)
            autolog_embed.add_field(name="Moderator", value=f"{interaction.user.mention} (`{interaction.user.id}`)", inline=True)
            autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
            autolog_embed.set_thumbnail(url=user.display_avatar.url)
            await AutoLogDispatcher.dispatch(self.bot, interaction.guild, "moderation", "timeouts", autolog_embed)
            return

        # Apply timeout case
        seconds = parse_duration_seconds(duration)
        if seconds is None or seconds <= 0:
            await interaction.followup.send(
                "Invalid `duration` format. Use values like `5m`, `1h`, `1d`, `7d`, or `28d`.",
                ephemeral=True,
            )
            return

        if seconds > 2419200:  # 28 days
            await interaction.followup.send("Timeout duration cannot exceed 28 days.", ephemeral=True)
            return

        until = datetime.now(timezone.utc) + timedelta(seconds=seconds)

        dm_sent = False
        if notify_user:
            dm_sent = await notify_moderated_user(
                target=user,
                guild=interaction.guild,
                action="Timed Out",
                reason=mod_reason,
                duration=duration,
            )

        try:
            await user.timeout(until, reason=f"{mod_reason} (By {interaction.user})")
        except discord.Forbidden:
            await interaction.followup.send("I do not have permissions to timeout this user.", ephemeral=True)
            return
        except discord.HTTPException as e:
            await interaction.followup.send(f"Failed to timeout user: {e}", ephemeral=True)
            return

        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_mod_log(
                guild_id=interaction.guild.id,
                target_id=user.id,
                moderator_id=interaction.user.id,
                action_type="TIMEOUT",
                reason=mod_reason,
                duration_seconds=seconds,
            )

        deduplicator.mark_action(interaction.guild.id, user.id, "TIMEOUT")

        view = create_v2_card_view(
            title="User Timed Out",
            fields=[
                ("Target", f"{user.mention} (`{user.id}`)", True),
                ("Moderator", interaction.user.mention, True),
                ("Duration", duration, True),
                ("DM Notification", "Sent" if dm_sent else ("Disabled" if not notify_user else "Failed (Blocked)"), True),
                ("Reason", mod_reason, False),
            ],
            thumbnail_url=user.display_avatar.url,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view, ephemeral=silent)

        # Dispatch to AutoLog
        autolog_embed = discord.Embed(
            title="Member Timed Out",
            color=COLOR_DEFAULT,
        )
        autolog_embed.set_author(name=f"{user} ({user.id})", icon_url=user.display_avatar.url)
        autolog_embed.add_field(name="Target", value=f"{user.mention} (`{user.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{interaction.user.mention} (`{interaction.user.id}`)", inline=True)
        autolog_embed.add_field(name="Duration", value=f"`{duration}` (Expires <t:{int(until.timestamp())}:R>)", inline=True)
        autolog_embed.add_field(name="DM Status", value="Sent" if dm_sent else ("Disabled" if not notify_user else "Blocked"), inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=user.display_avatar.url)

        action_view = ModActionLogView(self.bot, interaction.guild.id, user.id, action_type="TIMEOUT")
        await AutoLogDispatcher.dispatch(self.bot, interaction.guild, "moderation", "timeouts", autolog_embed, view=action_view)

    # --- UNBAN COMMAND ---
    @app_commands.command(name="unban", description="Unban a user from the server.")
    @command_cooldown(1, 2.0)
    @app_commands.checks.has_permissions(ban_members=True)
    @require_bot_in_guild()
    @app_commands.describe(
        user="Target user to unban (by mention or user ID)",
        reason="Reason for the unban",
    )
    async def unban(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        reason: Optional[str] = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer()

        mod_reason = reason or "No reason provided."

        try:
            await interaction.guild.unban(user, reason=f"{mod_reason} (By {interaction.user})")
        except discord.NotFound:
            await interaction.followup.send("This user is not currently banned.", ephemeral=True)
            return
        except discord.Forbidden:
            await interaction.followup.send("I do not have permissions to unban users.", ephemeral=True)
            return

        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_mod_log(
                guild_id=interaction.guild.id,
                target_id=user.id,
                moderator_id=interaction.user.id,
                action_type="UNBAN",
                reason=mod_reason,
            )
            await db.remove_temp_ban(interaction.guild.id, user.id)

        deduplicator.mark_action(interaction.guild.id, user.id, "UNBAN")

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

        # Dispatch to AutoLog
        autolog_embed = discord.Embed(
            title="Member Unbanned",
            color=COLOR_DEFAULT,
        )
        autolog_embed.set_author(name=f"{user} ({user.id})", icon_url=user.display_avatar.url)
        autolog_embed.add_field(name="Target", value=f"{user.mention} (`{user.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{interaction.user.mention} (`{interaction.user.id}`)", inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=user.display_avatar.url)
        await AutoLogDispatcher.dispatch(self.bot, interaction.guild, "moderation", "unbans", autolog_embed)

    # --- UNTIMEOUT COMMAND ---
    @app_commands.command(name="untimeout", description="Remove timeout from a server member.")
    @command_cooldown(1, 2.0)
    @app_commands.checks.has_permissions(moderate_members=True)
    @require_bot_in_guild()
    @app_commands.describe(
        user="Target member to remove timeout from",
        reason="Reason for lifting the timeout",
    )
    async def untimeout(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        reason: Optional[str] = None,
    ) -> None:
        if not interaction.guild or not interaction.guild.me:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer()
        mod_reason = reason or "No reason provided."

        if isinstance(interaction.user, discord.Member):
            err = check_hierarchy(interaction.user, user, interaction.guild.me)
            if err:
                await interaction.followup.send(err, ephemeral=True)
                return

        try:
            await user.timeout(None, reason=f"Timeout lifted by {interaction.user}: {mod_reason}")
        except discord.Forbidden:
            await interaction.followup.send("I do not have permissions to remove timeouts.", ephemeral=True)
            return

        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_mod_log(
                guild_id=interaction.guild.id,
                target_id=user.id,
                moderator_id=interaction.user.id,
                action_type="UNTIMEOUT",
                reason=mod_reason,
            )

        deduplicator.mark_action(interaction.guild.id, user.id, "UNTIMEOUT")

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

        # Dispatch to AutoLog
        autolog_embed = discord.Embed(
            title="Member Timeout Removed",
            color=COLOR_DEFAULT,
        )
        autolog_embed.set_author(name=f"{user} ({user.id})", icon_url=user.display_avatar.url)
        autolog_embed.add_field(name="Target", value=f"{user.mention} (`{user.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=f"{interaction.user.mention} (`{interaction.user.id}`)", inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=user.display_avatar.url)
        await AutoLogDispatcher.dispatch(self.bot, interaction.guild, "moderation", "timeouts", autolog_embed)

    # --- SLOWMODE COMMAND (Consolidated into Moderation Cog) ---
    @app_commands.command(name="slowmode", description="Set or view channel slowmode delay")
    @command_cooldown(1, 2.0)
    @app_commands.checks.has_permissions(manage_channels=True)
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

        delay = parse_duration_seconds(seconds)
        if delay is None:
            await interaction.followup.send(
                "Invalid format for `seconds`. Use values like `30s`, `5m`, or `1h`.", ephemeral=True
            )
            return

        if not 0 <= delay <= 21600:
            await interaction.followup.send(
                "Must be between 0 and 21600 seconds (6 hours).", ephemeral=True
            )
            return

        remove_after_seconds = None
        if remove_after is not None:
            remove_after_seconds = parse_duration_seconds(remove_after)
            if remove_after_seconds is None:
                await interaction.followup.send(
                    "Invalid `remove_after` format. Use values like `30s`, `5m`, or `1h`.", ephemeral=True
                )
                return

        try:
            await target.edit(
                slowmode_delay=delay,
                reason=f"Slowmode set by {interaction.user} ({interaction.user.id})",
            )
        except discord.Forbidden:
            await interaction.followup.send(
                f"I don't have permission to manage {target.mention}.", ephemeral=True
            )
            return

        msg = (
            f"Slowmode set to **{seconds}** in {target.mention}."
            if delay > 0
            else f"Slowmode disabled in {target.mention}."
        )
        if remove_after_seconds:
            msg += f" Will be automatically removed in **{remove_after}**."
        await interaction.followup.send(msg)

        # Dispatch to AutoLog
        if interaction.guild:
            autolog_embed = discord.Embed(
                title="Channel Slowmode Updated",
                color=COLOR_DEFAULT,
            )
            autolog_embed.add_field(name="Channel", value=target.mention, inline=True)
            autolog_embed.add_field(name="Moderator", value=interaction.user.mention, inline=True)
            autolog_embed.add_field(name="New Delay", value=f"`{delay}s`" if delay > 0 else "`Disabled (0s)`", inline=True)
            if remove_after:
                autolog_embed.add_field(name="Auto-Removal In", value=f"`{remove_after}`", inline=True)
            await AutoLogDispatcher.dispatch(self.bot, interaction.guild, "moderation", "slowmode", autolog_embed)

        # Auto-remove task
        if remove_after_seconds:
            async def _remove() -> None:
                await asyncio.sleep(remove_after_seconds)
                try:
                    await target.edit(
                        slowmode_delay=0,
                        reason=f"Slowmode auto-removed (originally set by {interaction.user})",
                    )
                    await target.send(f"Slowmode in {target.mention} has been automatically removed.")
                    if interaction.guild:
                        auto_rm_embed = discord.Embed(
                            title="Channel Slowmode Auto-Removed",
                            description=f"Temporary slowmode duration expired in {target.mention}. Delay reset to 0s.",
                            color=COLOR_DEFAULT,
                        )
                        await AutoLogDispatcher.dispatch(self.bot, interaction.guild, "moderation", "slowmode", auto_rm_embed)
                except (discord.Forbidden, discord.HTTPException):
                    pass

            asyncio.create_task(_remove())

    # --- WARN COMMAND ---
    @app_commands.command(name="warn", description="Issue a formal warning to a server member.")
    @command_cooldown(1, 2.0)
    @app_commands.checks.has_permissions(moderate_members=True)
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
        reason: Optional[str] = None,
        notify_user: bool = True,
        silent: bool = False,
    ) -> None:
        if not interaction.guild or not interaction.guild.me:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=silent)
        mod_reason = reason or "No reason provided."

        if isinstance(interaction.user, discord.Member):
            err = check_hierarchy(interaction.user, user, interaction.guild.me)
            if err:
                await interaction.followup.send(err, ephemeral=True)
                return

        # DM notification
        notified = False
        if notify_user:
            notified = await notify_moderated_user(
                target=user,
                guild=interaction.guild,
                action="Warned",
                reason=mod_reason,
            )

        # Database logging
        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_mod_log(
                guild_id=interaction.guild.id,
                target_id=user.id,
                moderator_id=interaction.user.id,
                action_type="WARN",
                reason=mod_reason,
            )

        deduplicator.mark_action(interaction.guild.id, user.id, "WARN")

        # Response view
        view = create_v2_card_view(
            title="Member Warned",
            fields=[
                ("Target", f"{user.mention} (`{user.id}`)", True),
                ("Moderator", interaction.user.mention, True),
                ("DM Delivery", "Delivered" if notified else "Failed / Skipped", True),
                ("Reason", mod_reason, False),
            ],
            thumbnail_url=user.display_avatar.url,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view, ephemeral=silent)

        # AutoLog dispatching
        autolog_embed = discord.Embed(
            title="Member Warned",
            color=COLOR_DEFAULT,
        )
        autolog_embed.add_field(name="Target", value=f"{user.mention} (`{user.id}`)", inline=True)
        autolog_embed.add_field(name="Moderator", value=interaction.user.mention, inline=True)
        autolog_embed.add_field(name="Reason", value=mod_reason, inline=False)
        autolog_embed.set_thumbnail(url=user.display_avatar.url)

        action_view = ModActionLogView(self.bot, interaction.guild.id, user.id, action_type="WARN")
        await AutoLogDispatcher.dispatch(self.bot, interaction.guild, "moderation", "warns", autolog_embed, view=action_view)

    # --- NUKE COMMAND ---
    @app_commands.command(name="nuke", description="Clone and re-create a channel to completely wipe all messages.")
    @command_cooldown(1, 10.0)
    @app_commands.checks.has_permissions(manage_channels=True)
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
        reason: Optional[str] = None,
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
        user_perms = target.permissions_for(interaction.user)
        if not user_perms.manage_channels:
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

        confirm_view = NukeConfirmView(
            bot=self.bot,
            moderator=interaction.user,
            target_channel=target,
            reason=reason,
            preserve_pins=preserve_pins,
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
    @app_commands.checks.has_permissions(moderate_members=True)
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

        db = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database connection unavailable.", ephemeral=True)
            return

        logs = await db.get_mod_logs(guild_id=interaction.guild.id, target_id=user.id if user else None)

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
        for entry in logs:
            action_badge = badge_map.get(entry["action_type"], entry["action_type"])
            created_ts = int(entry["created_at"].timestamp())
            target_str = f"<@{entry['target_id']}>" if not user else ""
            mod_str = f"<@{entry['moderator_id']}>"
            reason_str = entry["reason"] or "No reason provided"

            line = f"**{action_badge}** {target_str} by {mod_str} (<t:{created_ts}:R>)\n{EMOJI_REPLY} *Reason:* {reason_str}"
            description_lines.append(line)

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
