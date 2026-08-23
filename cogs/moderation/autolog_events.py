import asyncio
from datetime import datetime, timezone
import logging
from typing import Optional, Union, Any
import discord
from discord.ext import commands

from utils.autolog_dispatcher import AutoLogDispatcher, ModActionLogView, deduplicator
from utils.ui import COLOR_DEFAULT

logger = logging.getLogger("dexel.autolog")


class AutoLogEvents(commands.Cog):
    """Autonomous event listeners capturing native Discord actions and logging them to the master AutoLog channel."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # --- 1. BAN & UNBAN EVENTS ---
    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: Union[discord.User, discord.Member]) -> None:
        if deduplicator.is_deduplicated(guild.id, user.id, "BAN"):
            return

        moderator_str = "Unknown Moderator"
        mod_id = 0
        reason_str = "No reason provided (Manual Ban)"

        # Resolve Audit Log
        try:
            await asyncio.sleep(1.0)  # Brief pause for Discord audit log ingestion
            async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.ban):
                if entry.target and entry.target.id == user.id:
                    if entry.user:
                        moderator_str = f"{entry.user.mention} (`{entry.user.id}`)"
                        mod_id = entry.user.id
                    if entry.reason:
                        reason_str = entry.reason
                    break
        except discord.Forbidden:
            logger.debug(f"[AutoLog] Bot lacks 'View Audit Log' permission in guild {guild.id} ({guild.name}).")
        except Exception as e:
            logger.debug(f"[AutoLog] Could not fetch ban audit log in guild {guild.id}: {e}")

        # Record in mod_logs
        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=user.id,
                moderator_id=mod_id,
                action_type="BAN",
                reason=reason_str,
            )

        embed = discord.Embed(
            title="Member Banned (Discord Native)",
            color=COLOR_DEFAULT,
        )
        embed.set_author(name=f"{user} ({user.id})", icon_url=user.display_avatar.url)
        embed.add_field(name="Target", value=f"{user.mention} (`{user.id}`)", inline=True)
        embed.add_field(name="Moderator", value=moderator_str, inline=True)
        embed.add_field(name="Reason", value=reason_str, inline=False)
        embed.set_thumbnail(url=user.display_avatar.url)

        action_view = ModActionLogView(self.bot, guild.id, user.id, action_type="BAN")
        await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "bans", embed, view=action_view)

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        if deduplicator.is_deduplicated(guild.id, user.id, "UNBAN"):
            return

        moderator_str = "Unknown Moderator"
        mod_id = 0
        reason_str = "No reason provided (Manual Unban)"

        try:
            await asyncio.sleep(1.0)
            async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.unban):
                if entry.target and entry.target.id == user.id:
                    if entry.user:
                        moderator_str = f"{entry.user.mention} (`{entry.user.id}`)"
                        mod_id = entry.user.id
                    if entry.reason:
                        reason_str = entry.reason
                    break
        except discord.Forbidden:
            logger.debug(f"[AutoLog] Bot lacks 'View Audit Log' permission in guild {guild.id} ({guild.name}).")
        except Exception as e:
            logger.debug(f"[AutoLog] Could not fetch unban audit log in guild {guild.id}: {e}")

        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_mod_log(
                guild_id=guild.id,
                target_id=user.id,
                moderator_id=mod_id,
                action_type="UNBAN",
                reason=reason_str,
            )
            await db.remove_temp_ban(guild.id, user.id)

        embed = discord.Embed(
            title="Member Unbanned (Discord Native)",
            color=COLOR_DEFAULT,
        )
        embed.set_author(name=f"{user} ({user.id})", icon_url=user.display_avatar.url)
        embed.add_field(name="Target", value=f"{user.mention} (`{user.id}`)", inline=True)
        embed.add_field(name="Moderator", value=moderator_str, inline=True)
        embed.add_field(name="Reason", value=reason_str, inline=False)
        embed.set_thumbnail(url=user.display_avatar.url)

        await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "unbans", embed)

    # --- 2. MEMBER JOIN, LEAVE & MANUAL KICK ---
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        created_ts = int(member.created_at.timestamp())
        embed = discord.Embed(
            title="Member Joined",
            color=COLOR_DEFAULT,
        )
        embed.set_author(name=f"{member} ({member.id})", icon_url=member.display_avatar.url)
        embed.add_field(name="Member", value=f"{member.mention} (`{member.id}`)", inline=True)
        embed.add_field(name="Account Created", value=f"<t:{created_ts}:F> (<t:{created_ts}:R>)", inline=True)
        embed.add_field(name="Type", value="Bot" if member.bot else "Human", inline=True)
        embed.add_field(name="Server Member Count", value=f"**{member.guild.member_count:,}**", inline=True)
        embed.set_thumbnail(url=member.display_avatar.url)

        await AutoLogDispatcher.dispatch(self.bot, member.guild, "members", "member_joins", embed)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        guild = member.guild
        if deduplicator.is_deduplicated(guild.id, member.id, "KICK") or deduplicator.is_deduplicated(guild.id, member.id, "BAN"):
            return

        # Check if this remove was a manual kick via Audit Log
        is_kick = False
        moderator_str = "Unknown Moderator"
        mod_id = 0
        reason_str = "No reason provided"

        try:
            await asyncio.sleep(1.0)
            async for entry in guild.audit_logs(limit=3, action=discord.AuditLogAction.kick):
                if entry.target and entry.target.id == member.id:
                    delta = (datetime.now(timezone.utc) - entry.created_at).total_seconds()
                    if delta < 15.0:
                        is_kick = True
                        if entry.user:
                            moderator_str = f"{entry.user.mention} (`{entry.user.id}`)"
                            mod_id = entry.user.id
                        if entry.reason:
                            reason_str = entry.reason
                        break
        except discord.Forbidden:
            logger.debug(f"[AutoLog] Bot lacks 'View Audit Log' permission in guild {guild.id} ({guild.name}).")
        except Exception as e:
            logger.debug(f"[AutoLog] Could not fetch kick audit log in guild {guild.id}: {e}")

        if is_kick:
            db = getattr(self.bot, "db_manager", None)
            if db:
                await db.add_mod_log(
                    guild_id=guild.id,
                    target_id=member.id,
                    moderator_id=mod_id,
                    action_type="KICK",
                    reason=reason_str,
                )

            embed = discord.Embed(
                title="Member Kicked (Discord Native)",
                color=COLOR_DEFAULT,
            )
            embed.set_author(name=f"{member} ({member.id})", icon_url=member.display_avatar.url)
            embed.add_field(name="Target", value=f"{member.mention} (`{member.id}`)", inline=True)
            embed.add_field(name="Moderator", value=moderator_str, inline=True)
            embed.add_field(name="Reason", value=reason_str, inline=False)
            embed.set_thumbnail(url=member.display_avatar.url)

            action_view = ModActionLogView(self.bot, guild.id, member.id, action_type="KICK")
            await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "kicks", embed, view=action_view)
            return

        # Regular Member Leave
        joined_ts = int(member.joined_at.timestamp()) if member.joined_at else None
        joined_str = f"<t:{joined_ts}:R>" if joined_ts else "Unknown"

        embed = discord.Embed(
            title="Member Left",
            color=COLOR_DEFAULT,
        )
        embed.set_author(name=f"{member} ({member.id})", icon_url=member.display_avatar.url)
        embed.add_field(name="Member", value=f"{member.mention} (`{member.id}`)", inline=True)
        embed.add_field(name="Joined Server", value=joined_str, inline=True)
        embed.add_field(name="Remaining Members", value=f"**{guild.member_count:,}**", inline=True)
        embed.set_thumbnail(url=member.display_avatar.url)

        await AutoLogDispatcher.dispatch(self.bot, guild, "members", "member_leaves", embed)

    # --- 3. MEMBER UPDATES (TIMEOUTS, ROLES, NICKNAMES) ---
    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        guild = after.guild

        # Timeout Applied
        now_utc = datetime.now(timezone.utc)
        before_timed_out = before.timed_out_until is not None and before.timed_out_until > now_utc
        after_timed_out = after.timed_out_until is not None and after.timed_out_until > now_utc

        if not before_timed_out and after_timed_out:
            if not deduplicator.is_deduplicated(guild.id, after.id, "TIMEOUT"):
                exp_ts = int(after.timed_out_until.timestamp())
                embed = discord.Embed(
                    title="Member Timed Out (Discord Native)",
                    color=COLOR_DEFAULT,
                )
                embed.set_author(name=f"{after} ({after.id})", icon_url=after.display_avatar.url)
                embed.add_field(name="Target", value=f"{after.mention} (`{after.id}`)", inline=True)
                embed.add_field(name="Expires", value=f"<t:{exp_ts}:F> (<t:{exp_ts}:R>)", inline=True)
                embed.set_thumbnail(url=after.display_avatar.url)

                action_view = ModActionLogView(self.bot, guild.id, after.id, action_type="TIMEOUT")
                await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "timeouts", embed, view=action_view)

        elif before_timed_out and not after_timed_out:
            if not deduplicator.is_deduplicated(guild.id, after.id, "UNTIMEOUT"):
                embed = discord.Embed(
                    title="Member Timeout Lifted (Discord Native)",
                    color=COLOR_DEFAULT,
                )
                embed.set_author(name=f"{after} ({after.id})", icon_url=after.display_avatar.url)
                embed.add_field(name="Target", value=f"{after.mention} (`{after.id}`)", inline=True)
                embed.set_thumbnail(url=after.display_avatar.url)

                await AutoLogDispatcher.dispatch(self.bot, guild, "moderation", "timeouts", embed)

        # Role Additions / Removals
        added_roles = [r for r in after.roles if r not in before.roles]
        removed_roles = [r for r in before.roles if r not in after.roles]

        if added_roles or removed_roles:
            embed = discord.Embed(
                title="Member Roles Updated",
                color=COLOR_DEFAULT,
            )
            embed.set_author(name=f"{after} ({after.id})", icon_url=after.display_avatar.url)
            embed.add_field(name="Member", value=f"{after.mention} (`{after.id}`)", inline=True)
            if added_roles:
                embed.add_field(name="Roles Added", value=" ".join([r.mention for r in added_roles]), inline=False)
            if removed_roles:
                embed.add_field(name="Roles Removed", value=" ".join([r.mention for r in removed_roles]), inline=False)
            embed.set_thumbnail(url=after.display_avatar.url)

            await AutoLogDispatcher.dispatch(self.bot, guild, "members", "member_role_changes", embed)

        # Nickname Changes
        if before.nick != after.nick:
            embed = discord.Embed(
                title="Member Nickname Changed",
                color=COLOR_DEFAULT,
            )
            embed.set_author(name=f"{after} ({after.id})", icon_url=after.display_avatar.url)
            embed.add_field(name="Member", value=f"{after.mention} (`{after.id}`)", inline=True)
            embed.add_field(name="Before", value=f"`{before.nick or before.name}`", inline=True)
            embed.add_field(name="After", value=f"`{after.nick or after.name}`", inline=True)
            embed.set_thumbnail(url=after.display_avatar.url)

            await AutoLogDispatcher.dispatch(self.bot, guild, "members", "member_nick_changes", embed)

    # --- 4. MESSAGE SAFETY (DELETES, BULK PURGES, EDITS) ---
    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if not payload.guild_id:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        channel = guild.get_channel(payload.channel_id)
        channel_mention = channel.mention if isinstance(channel, (discord.TextChannel, discord.Thread)) else f"<#{payload.channel_id}>"

        if payload.cached_message:
            message = payload.cached_message
            if message.author and message.author.bot:
                return

            embed = discord.Embed(
                title="Message Deleted",
                color=COLOR_DEFAULT,
            )
            embed.set_author(name=f"{message.author} ({message.author.id})", icon_url=message.author.display_avatar.url)
            embed.add_field(name="Author", value=f"{message.author.mention} (`{message.author.id}`)", inline=True)
            embed.add_field(name="Channel", value=channel_mention, inline=True)

            content_str = message.content[:1000] if message.content else "_No text content_"
            embed.add_field(name="Content", value=content_str, inline=False)

            if message.attachments:
                att_names = [f"`{a.filename}` ({round(a.size/1024, 1)} KB)" for a in message.attachments]
                embed.add_field(name="Attachments", value="\n".join(att_names[:5]), inline=False)

            embed.set_footer(text=f"Message ID: {message.id}")
        else:
            embed = discord.Embed(
                title="Message Deleted (Uncached)",
                description="_Message content was not in cache (e.g. sent prior to bot restart or older message)._",
                color=COLOR_DEFAULT,
            )
            embed.add_field(name="Channel", value=channel_mention, inline=True)
            embed.set_footer(text=f"Message ID: {payload.message_id}")

        await AutoLogDispatcher.dispatch(self.bot, guild, "messages", "message_deletes", embed)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        if not payload.guild_id:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        channel = guild.get_channel(payload.channel_id)
        channel_mention = channel.mention if isinstance(channel, (discord.TextChannel, discord.Thread)) else f"<#{payload.channel_id}>"

        embed = discord.Embed(
            title="Bulk Messages Deleted",
            color=COLOR_DEFAULT,
        )
        embed.add_field(name="Messages Purged", value=f"**{len(payload.message_ids)}** messages", inline=True)
        embed.add_field(name="Channel", value=channel_mention, inline=True)

        if payload.cached_messages:
            authors = set(m.author.name for m in payload.cached_messages if m.author)
            if authors:
                embed.add_field(name="Authors (Cached)", value=f"{len(authors)} users ({', '.join(list(authors)[:5])})", inline=False)

        embed.set_footer(text="Purge event completed")
        await AutoLogDispatcher.dispatch(self.bot, guild, "messages", "bulk_deletes", embed)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if not payload.guild_id:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        if payload.cached_message:
            before = payload.cached_message
            if before.author.bot:
                return

            new_content = payload.data.get("content")
            if new_content is None or before.content == new_content:
                return

            channel = guild.get_channel(payload.channel_id)
            jump_url = f"https://discord.com/channels/{payload.guild_id}/{payload.channel_id}/{payload.message_id}"

            embed = discord.Embed(
                title="Message Edited",
                color=COLOR_DEFAULT,
            )
            embed.set_author(name=f"{before.author} ({before.author.id})", icon_url=before.author.display_avatar.url)
            embed.add_field(name="Author", value=f"{before.author.mention} (`{before.author.id}`)", inline=True)
            embed.add_field(name="Channel", value=channel.mention if isinstance(channel, (discord.TextChannel, discord.Thread)) else f"<#{payload.channel_id}>", inline=True)
            embed.add_field(name="Jump Link", value=f"[Go to message]({jump_url})", inline=True)

            embed.add_field(name="Before", value=before.content[:500] if before.content else "_Empty_", inline=False)
            embed.add_field(name="After", value=new_content[:500] if new_content else "_Empty_", inline=False)
            embed.set_footer(text=f"Message ID: {payload.message_id}")

            await AutoLogDispatcher.dispatch(self.bot, guild, "messages", "message_edits", embed)

    # --- 5. SERVER, CHANNEL & ROLE UPDATES ---
    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        embed = discord.Embed(
            title="Channel Created",
            color=COLOR_DEFAULT,
        )
        embed.add_field(name="Channel", value=f"{channel.mention} (`{channel.id}`)", inline=True)
        embed.add_field(name="Type", value=str(channel.type).capitalize(), inline=True)
        if channel.category:
            embed.add_field(name="Category", value=channel.category.name, inline=True)

        await AutoLogDispatcher.dispatch(self.bot, channel.guild, "server", "channel_updates", embed)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        embed = discord.Embed(
            title="Channel Deleted",
            color=COLOR_DEFAULT,
        )
        embed.add_field(name="Channel Name", value=f"#{channel.name} (`{channel.id}`)", inline=True)
        embed.add_field(name="Type", value=str(channel.type).capitalize(), inline=True)
        if channel.category:
            embed.add_field(name="Category", value=channel.category.name, inline=True)

        await AutoLogDispatcher.dispatch(self.bot, channel.guild, "server", "channel_updates", embed)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        embed = discord.Embed(
            title="Role Created",
            color=COLOR_DEFAULT,
        )
        embed.add_field(name="Role", value=f"{role.mention} (`{role.id}`)", inline=True)
        embed.add_field(name="Color", value=str(role.color), inline=True)
        embed.add_field(name="Mentionable", value="Yes" if role.mentionable else "No", inline=True)

        await AutoLogDispatcher.dispatch(self.bot, role.guild, "server", "role_updates", embed)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        embed = discord.Embed(
            title="Role Deleted",
            color=COLOR_DEFAULT,
        )
        embed.add_field(name="Role Name", value=f"`@{role.name}` (`{role.id}`)", inline=True)
        embed.add_field(name="Color", value=str(role.color), inline=True)

        await AutoLogDispatcher.dispatch(self.bot, role.guild, "server", "role_updates", embed)

    # --- 6. VOICE ACTIVITY ---
    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild

        # Joined Voice
        if before.channel is None and after.channel is not None:
            embed = discord.Embed(
                title="Voice Channel Joined",
                color=COLOR_DEFAULT,
            )
            embed.set_author(name=f"{member} ({member.id})", icon_url=member.display_avatar.url)
            embed.add_field(name="Member", value=f"{member.mention} (`{member.id}`)", inline=True)
            embed.add_field(name="Channel", value=after.channel.name, inline=True)
            await AutoLogDispatcher.dispatch(self.bot, guild, "voice", "voice_events", embed)

        # Left Voice
        elif before.channel is not None and after.channel is None:
            embed = discord.Embed(
                title="Voice Channel Left",
                color=COLOR_DEFAULT,
            )
            embed.set_author(name=f"{member} ({member.id})", icon_url=member.display_avatar.url)
            embed.add_field(name="Member", value=f"{member.mention} (`{member.id}`)", inline=True)
            embed.add_field(name="Channel", value=before.channel.name, inline=True)
            await AutoLogDispatcher.dispatch(self.bot, guild, "voice", "voice_events", embed)

        # Switched Channel
        elif before.channel is not None and after.channel is not None and before.channel.id != after.channel.id:
            embed = discord.Embed(
                title="Voice Channel Switched",
                color=COLOR_DEFAULT,
            )
            embed.set_author(name=f"{member} ({member.id})", icon_url=member.display_avatar.url)
            embed.add_field(name="Member", value=f"{member.mention} (`{member.id}`)", inline=True)
            embed.add_field(name="From", value=before.channel.name, inline=True)
            embed.add_field(name="To", value=after.channel.name, inline=True)
            await AutoLogDispatcher.dispatch(self.bot, guild, "voice", "voice_events", embed)

    # --- 7. DISCORD AUTOMOD TRIGGERS ---
    @commands.Cog.listener()
    async def on_automod_action_execution(self, execution: Any) -> None:
        guild = execution.guild
        if not guild:
            return

        embed = discord.Embed(
            title="Discord AutoMod Triggered",
            color=COLOR_DEFAULT,
        )
        user_str = f"<@{execution.user_id}> (`{execution.user_id}`)"
        embed.add_field(name="User", value=user_str, inline=True)
        embed.add_field(name="Rule Name", value=f"`{execution.rule_trigger_type}`", inline=True)
        if execution.channel:
            embed.add_field(name="Channel", value=execution.channel.mention if isinstance(execution.channel, (discord.TextChannel, discord.Thread)) else str(execution.channel), inline=True)

        if execution.matched_keyword:
            embed.add_field(name="Matched Keyword", value=f"`{execution.matched_keyword}`", inline=True)

        if execution.content:
            embed.add_field(name="Triggered Content", value=execution.content[:500], inline=False)

        await AutoLogDispatcher.dispatch(self.bot, guild, "automod", "automod", embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AutoLogEvents(bot))
