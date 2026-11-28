import asyncio
from datetime import datetime, timezone
import logging
from typing import Optional, Union, Any
import discord
from discord.ext import commands

from utils.autolog_dispatcher import AutoLogDispatcher, ModActionLogView, deduplicator
from utils.config_cache import ConfigCacheManager
from utils.crypto import scrub_sensitive_data
from utils.ui import COLOR_DEFAULT, ModernV2LayoutView

logger = logging.getLogger("dexel.autolog")


class AutoLogEvents(commands.Cog):
    """Autonomous event listeners capturing native Discord actions and logging them to the master AutoLog channel."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _is_active(self, guild_id: Optional[int]) -> bool:
        if not guild_id:
            return False
        if getattr(self.bot, "guild_registry", None):
            return await self.bot.guild_registry.is_config_active(guild_id, "autolog")
        return False

    # --- 1. BAN & UNBAN EVENTS ---
    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: Union[discord.User, discord.Member]) -> None:
        if not await self._is_active(guild.id):
            return

        if deduplicator.is_deduplicated(guild.id, user.id, "BAN"):
            return

        # Mark action immediately to prevent duplicate "Member Left" log from on_member_remove
        deduplicator.mark_action(guild.id, user.id, "BAN")

        moderator_str = "Unknown Moderator"
        mod_id = 0
        reason_str = "No reason provided (Manual Ban)"

        # Resolve Audit Log
        try:
            await asyncio.sleep(1.0)  # Brief pause for Discord audit log ingestion
            async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.ban):
                if entry.target and entry.target.id == user.id:
                    delta = (datetime.now(timezone.utc) - entry.created_at).total_seconds()
                    if delta < 15.0:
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

        # Record in mod_logs concurrently
        db = getattr(self.bot, "db_manager", None)
        if db:
            asyncio.create_task(
                db.add_mod_log(
                    guild_id=guild.id,
                    target_id=user.id,
                    moderator_id=mod_id,
                    action_type="BAN",
                    reason=reason_str,
                )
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
        if not await self._is_active(guild.id):
            return

        if deduplicator.is_deduplicated(guild.id, user.id, "UNBAN"):
            return

        deduplicator.mark_action(guild.id, user.id, "UNBAN")

        moderator_str = "Unknown Moderator"
        mod_id = 0
        reason_str = "No reason provided (Manual Unban)"

        try:
            await asyncio.sleep(1.0)
            async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.unban):
                if entry.target and entry.target.id == user.id:
                    delta = (datetime.now(timezone.utc) - entry.created_at).total_seconds()
                    if delta < 15.0:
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
            asyncio.create_task(
                db.add_mod_log(
                    guild_id=guild.id,
                    target_id=user.id,
                    moderator_id=mod_id,
                    action_type="UNBAN",
                    reason=reason_str,
                )
            )
            asyncio.create_task(db.remove_temp_ban(guild.id, user.id))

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
        if not await self._is_active(member.guild.id):
            return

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
        if not await self._is_active(member.guild.id):
            return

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
                asyncio.create_task(
                    db.add_mod_log(
                        guild_id=guild.id,
                        target_id=member.id,
                        moderator_id=mod_id,
                        action_type="KICK",
                        reason=reason_str,
                    )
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
        if not await self._is_active(guild.id):
            return

        # Timeout Applied
        now_utc = datetime.now(timezone.utc)
        before_timed_out = before.timed_out_until is not None and before.timed_out_until > now_utc
        after_timed_out = after.timed_out_until is not None and after.timed_out_until > now_utc

        if not before_timed_out and after_timed_out:
            if not deduplicator.is_deduplicated(guild.id, after.id, "TIMEOUT"):
                deduplicator.mark_action(guild.id, after.id, "TIMEOUT")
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
                deduplicator.mark_action(guild.id, after.id, "UNTIMEOUT")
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
        if not payload.guild_id or not await self._is_active(payload.guild_id):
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

            raw_content = message.content[:1000] if message.content else ""
            content_str = scrub_sensitive_data(raw_content) if raw_content else "_No text content_"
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
        if not payload.guild_id or not await self._is_active(payload.guild_id):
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
        if not payload.guild_id or not await self._is_active(payload.guild_id):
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

            before_str = scrub_sensitive_data(before.content[:500]) if before.content else "_Empty_"
            after_str = scrub_sensitive_data(new_content[:500]) if new_content else "_Empty_"
            embed.add_field(name="Before", value=before_str, inline=False)
            embed.add_field(name="After", value=after_str, inline=False)
            embed.set_footer(text=f"Message ID: {payload.message_id}")

            btn_view = ModernV2LayoutView(timeout=None)
            btn_row = discord.ui.ActionRow()
            btn_row.add_item(discord.ui.Button(label="Go to message", url=jump_url, style=discord.ButtonStyle.link))
            btn_view.add_item(btn_row)

            await AutoLogDispatcher.dispatch(self.bot, guild, "messages", "message_edits", embed, view=btn_view)

    # --- 5. SERVER, CHANNEL & ROLE UPDATES ---
    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        if not channel.guild or not await self._is_active(channel.guild.id):
            return
        if deduplicator.is_deduplicated(channel.guild.id, channel.id, "NUKE_CREATE"):
            return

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
        if not channel.guild or not await self._is_active(channel.guild.id):
            return
        if deduplicator.is_deduplicated(channel.guild.id, channel.id, "NUKE"):
            return

        db = getattr(self.bot, "db_manager", None)
        if db:
            config = await AutoLogDispatcher._get_cached_config(db, channel.guild.id)
            if config.get("channel_id") == channel.id:
                AutoLogDispatcher.invalidate_config_cache(channel.guild.id)
                ConfigCacheManager.invalidate_guild(self.bot, channel.guild.id, "autolog")
                await db.update_module_config("autolog", channel.guild.id, channel_id=None)
                return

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
        if not role.guild or not await self._is_active(role.guild.id):
            return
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
        if not role.guild or not await self._is_active(role.guild.id):
            return
        embed = discord.Embed(
            title="Role Deleted",
            color=COLOR_DEFAULT,
        )
        embed.add_field(name="Role Name", value=f"`@{role.name}` (`{role.id}`)", inline=True)
        embed.add_field(name="Color", value=str(role.color), inline=True)

        await AutoLogDispatcher.dispatch(self.bot, role.guild, "server", "role_updates", embed)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel) -> None:
        if not after.guild or not await self._is_active(after.guild.id):
            return
        # 1. Slowmode Changes
        b_slow = getattr(before, "slowmode_delay", 0)
        a_slow = getattr(after, "slowmode_delay", 0)
        if b_slow != a_slow:
            if not deduplicator.is_deduplicated(after.guild.id, after.id, "SLOWMODE"):
                deduplicator.mark_action(after.guild.id, after.id, "SLOWMODE")
                embed = discord.Embed(
                    title="Channel Slowmode Updated",
                    color=COLOR_DEFAULT,
                )
                embed.add_field(name="Channel", value=f"{after.mention} (`{after.id}`)", inline=True)
                embed.add_field(name="Old Delay", value=f"`{b_slow}s`" if b_slow > 0 else "`Disabled (0s)`", inline=True)
                embed.add_field(name="New Delay", value=f"`{a_slow}s`" if a_slow > 0 else "`Disabled (0s)`", inline=True)
                await AutoLogDispatcher.dispatch(self.bot, after.guild, "moderation", "slowmode", embed)

        # 2. General Channel Setting Updates
        changes = []
        if before.name != after.name:
            changes.append(f"• **Name:** `#{before.name}` → `#{after.name}`")
        if getattr(before, "topic", None) != getattr(after, "topic", None):
            changes.append("• **Topic:** Modified")
        if getattr(before, "nsfw", False) != getattr(after, "nsfw", False):
            changes.append(f"• **NSFW:** `{'Yes' if getattr(before, 'nsfw', False) else 'No'}` → `{'Yes' if getattr(after, 'nsfw', False) else 'No'}`")
        if getattr(before, "category", None) != getattr(after, "category", None):
            b_cat = before.category.name if before.category else "None"
            a_cat = after.category.name if after.category else "None"
            changes.append(f"• **Category:** `{b_cat}` → `{a_cat}`")

        if changes:
            embed = discord.Embed(
                title="Channel Settings Updated",
                color=COLOR_DEFAULT,
            )
            embed.add_field(name="Channel", value=f"{after.mention} (`{after.id}`)", inline=True)
            embed.add_field(name="Changes", value="\n".join(changes), inline=False)
            await AutoLogDispatcher.dispatch(self.bot, after.guild, "server", "channel_updates", embed)

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        if not after.guild or not await self._is_active(after.guild.id):
            return
        changes = []
        if before.name != after.name:
            changes.append(f"• **Name:** `@{before.name}` → `@{after.name}`")
        if before.color != after.color:
            changes.append(f"• **Color:** `{before.color}` → `{after.color}`")
        if before.hoist != after.hoist:
            changes.append(f"• **Hoisted:** `{'Yes' if after.hoist else 'No'}`")
        if before.mentionable != after.mentionable:
            changes.append(f"• **Mentionable:** `{'Yes' if after.mentionable else 'No'}`")
        if before.permissions != after.permissions:
            added_perms = [p[0].replace("_", " ").title() for p in after.permissions if p[1] and not getattr(before.permissions, p[0])]
            removed_perms = [p[0].replace("_", " ").title() for p in before.permissions if p[1] and not getattr(after.permissions, p[0])]
            if added_perms:
                changes.append(f"• **Granted:** `+{', '.join(added_perms[:4])}`" + (f" (+{len(added_perms)-4} more)" if len(added_perms) > 4 else ""))
            if removed_perms:
                changes.append(f"• **Revoked:** `-{', '.join(removed_perms[:4])}`" + (f" (+{len(removed_perms)-4} more)" if len(removed_perms) > 4 else ""))

        if changes:
            embed = discord.Embed(
                title="Role Updated",
                color=COLOR_DEFAULT,
            )
            embed.add_field(name="Role", value=f"{after.mention} (`{after.id}`)", inline=True)
            embed.add_field(name="Changes", value="\n".join(changes), inline=False)
            await AutoLogDispatcher.dispatch(self.bot, after.guild, "server", "role_updates", embed)

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        if not after or not await self._is_active(after.id):
            return
        changes = []
        if before.name != after.name:
            changes.append(f"• **Server Name:** `{before.name}` → `{after.name}`")
        if before.icon != after.icon:
            changes.append("• **Server Icon:** Updated")
        if before.banner != after.banner:
            changes.append("• **Server Banner:** Updated")
        if before.description != after.description:
            changes.append("• **Description:** Updated")
        if getattr(before, "vanity_url_code", None) != getattr(after, "vanity_url_code", None):
            changes.append(f"• **Vanity URL:** `discord.gg/{getattr(before, 'vanity_url_code', 'None')}` → `discord.gg/{getattr(after, 'vanity_url_code', 'None')}`")
        if before.verification_level != after.verification_level:
            changes.append(f"• **Verification:** `{before.verification_level.name}` → `{after.verification_level.name}`")
        if before.afk_channel != after.afk_channel:
            b_afk = before.afk_channel.name if before.afk_channel else "None"
            a_afk = after.afk_channel.name if after.afk_channel else "None"
            changes.append(f"• **AFK Channel:** `#{b_afk}` → `#{a_afk}`")

        if changes:
            embed = discord.Embed(
                title="Server Settings Updated",
                color=COLOR_DEFAULT,
            )
            if after.icon:
                embed.set_thumbnail(url=after.icon.url)
            embed.add_field(name="Changes", value="\n".join(changes), inline=False)
            await AutoLogDispatcher.dispatch(self.bot, after, "server", "server_updates", embed)

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite) -> None:
        guild = invite.guild
        if not isinstance(guild, discord.Guild) or not await self._is_active(guild.id):
            return
        embed = discord.Embed(
            title="Invite Created",
            color=COLOR_DEFAULT,
        )
        inviter_str = f"{invite.inviter.mention} (`{invite.inviter.id}`)" if invite.inviter else "Unknown Creator"
        embed.add_field(name="Code", value=f"`{invite.code}`", inline=True)
        embed.add_field(name="Created By", value=inviter_str, inline=True)
        if invite.channel:
            embed.add_field(name="Target Channel", value=invite.channel.mention if isinstance(invite.channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)) else str(invite.channel), inline=True)
        max_uses_str = str(invite.max_uses) if invite.max_uses and invite.max_uses > 0 else "Unlimited"
        embed.add_field(name="Max Uses", value=max_uses_str, inline=True)
        max_age_str = f"{invite.max_age}s" if invite.max_age and invite.max_age > 0 else "Never expires"
        embed.add_field(name="Duration", value=max_age_str, inline=True)
        await AutoLogDispatcher.dispatch(self.bot, guild, "server", "invite_events", embed)

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite) -> None:
        guild = invite.guild
        if not isinstance(guild, discord.Guild) or not await self._is_active(guild.id):
            return
        embed = discord.Embed(
            title="Invite Deleted",
            color=COLOR_DEFAULT,
        )
        embed.add_field(name="Code", value=f"`{invite.code}`", inline=True)
        if invite.channel:
            embed.add_field(name="Target Channel", value=invite.channel.mention if isinstance(invite.channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)) else str(invite.channel), inline=True)
        await AutoLogDispatcher.dispatch(self.bot, guild, "server", "invite_events", embed)

    # --- 6. VOICE ACTIVITY ---
    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild
        if not guild or not await self._is_active(guild.id):
            return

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
        if not guild or not await self._is_active(guild.id):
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

        btn_view = None
        if getattr(execution, "message_id", None) and getattr(execution, "channel_id", None):
            jump_url = f"https://discord.com/channels/{guild.id}/{execution.channel_id}/{execution.message_id}"
            embed.add_field(name="Jump Link", value=f"[Go to message]({jump_url})", inline=True)
            btn_view = ModernV2LayoutView(timeout=None)
            btn_row = discord.ui.ActionRow()
            btn_row.add_item(discord.ui.Button(label="Go to message", url=jump_url, style=discord.ButtonStyle.link))
            btn_view.add_item(btn_row)

        await AutoLogDispatcher.dispatch(self.bot, guild, "automod", "automod", embed, view=btn_view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AutoLogEvents(bot))
