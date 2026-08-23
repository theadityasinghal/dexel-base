import asyncio
from datetime import datetime, timezone, timedelta
import traceback
from typing import Optional, Any, Dict
import discord
from discord import app_commands
from discord.ext import commands

from config import config
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.image_generator import GreetingType, ImageGenerator
from utils.invite_tracker import InviteTracker
from utils.ui import COLOR_DEFAULT, create_v2_card_view, ModernV2LayoutView
from cogs.server.greetings_ui import GreetingMainDashboardView


def format_time_duration(delta: timedelta) -> str:
    """Format a timedelta into a human-readable string (e.g., '3 months, 12 days')."""
    total_seconds = max(0, int(delta.total_seconds()))
    if total_seconds < 60:
        return f"{total_seconds} second{'s' if total_seconds != 1 else ''}"
    minutes = total_seconds // 60
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    days = hours // 24
    if days < 30:
        return f"{days} day{'s' if days != 1 else ''}"
    months = days // 30
    rem_days = days % 30
    if months < 12:
        return f"{months} month{'s' if months != 1 else ''}" + (f", {rem_days} day{'s' if rem_days != 1 else ''}" if rem_days else "")
    years = days // 365
    rem_months = (days % 365) // 30
    return f"{years} year{'s' if years != 1 else ''}" + (f", {rem_months} month{'s' if rem_months != 1 else ''}" if rem_months else "")


def get_ordinal(n: int) -> str:
    """Format an integer into an ordinal string (e.g., 1 -> '1st', 22 -> '22nd')."""
    if 11 <= (n % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def resolve_greeting_placeholders(
    member: discord.Member,
    guild: Optional[discord.Guild] = None,
    inviter_user: Optional[Any] = None,
    inviter_invites: int = 0,
) -> Dict[str, str]:
    """Resolve dynamic placeholders for join and leave greeting messages."""
    target_guild = guild or member.guild
    now = datetime.now(timezone.utc)

    # Account creation info
    created_at_str = member.created_at.strftime("%b %d, %Y") if member.created_at else "Unknown"
    days_old = (now - member.created_at).days if member.created_at else 0
    account_age_str = f"{days_old} day{'s' if days_old != 1 else ''} old"

    # Server join duration
    if getattr(member, "joined_at", None) and member.joined_at:
        joined_at_str = member.joined_at.strftime("%b %d, %Y")
        duration_delta = now - member.joined_at
        joined_duration_str = format_time_duration(duration_delta)
    else:
        joined_at_str = "Unknown"
        joined_duration_str = "Recently"

    member_count = target_guild.member_count or 0
    ordinal_str = get_ordinal(member_count)

    # Server Owner
    server_owner_str = target_guild.owner.display_name if target_guild.owner else "Server Owner"
    server_owner_mention = target_guild.owner.mention if target_guild.owner else "@owner"

    # Rules Channel
    rules_channel = target_guild.rules_channel
    if not rules_channel:
        rules_channel = next((c for c in target_guild.text_channels if "rule" in c.name.lower()), None)
    rules_channel_mention = rules_channel.mention if rules_channel else "None"

    # Inviter Info
    inv_name = inviter_user.display_name if inviter_user else "Unknown"
    inv_mention = inviter_user.mention if inviter_user else "@Unknown"

    server_icon_url = str(target_guild.icon.url) if target_guild.icon else ""
    boost_count = str(getattr(target_guild, "premium_subscription_count", 0) or 0)
    boost_tier = f"Level {getattr(target_guild, 'premium_tier', 0)}"

    return {
        "mention": member.mention,
        "username": member.display_name,
        "user_id": str(member.id),
        "server": target_guild.name,
        "server_id": str(target_guild.id),
        "server_owner": server_owner_str,
        "server_owner_mention": server_owner_mention,
        "server_icon": server_icon_url,
        "rules_channel": rules_channel_mention,
        "member_count": str(member_count),
        "member_count_ordinal": ordinal_str,
        "created_at": created_at_str,
        "account_age": account_age_str,
        "joined_at": joined_at_str,
        "joined_duration": joined_duration_str,
        "inviter": inv_name,
        "inviter_mention": inv_mention,
        "inviter_invites": str(inviter_invites),
        "boost_count": boost_count,
        "boost_tier": boost_tier,
    }


def apply_placeholders(template: str, placeholders: Dict[str, str]) -> str:
    """Replace all {key} tokens in template string with their resolved values."""
    text = template
    for key, val in placeholders.items():
        text = text.replace(f"{{{key}}}", str(val))
    return text


class Greeting(commands.Cog):
    """Modular Join and Leave Greetings configuration and processing cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.image_gen = ImageGenerator()
        self.invite_tracker = InviteTracker()

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            await self.invite_tracker.update_guild_cache(guild)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self.invite_tracker.update_guild_cache(guild)

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite) -> None:
        if invite.guild and isinstance(invite.guild, discord.Guild):
            await self.invite_tracker.update_guild_cache(invite.guild)

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite) -> None:
        if invite.guild and isinstance(invite.guild, discord.Guild):
            await self.invite_tracker.update_guild_cache(invite.guild)

    def _hex_to_color(self, hex_str: str, default: discord.Color) -> discord.Color:
        try:
            clean_hex = hex_str.lstrip("#")
            return discord.Color(int(clean_hex, 16))
        except Exception:
            return default

    @app_commands.command(name="greeting", description="Configure join and leave greetings system")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def greeting(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()

        if not interaction.guild or not interaction.user:
            await interaction.followup.send("This command must be run in a server.")
            return

        # Permissions check
        if isinstance(interaction.user, discord.Member) and not interaction.user.guild_permissions.manage_guild:
            perm_view = create_v2_card_view(
                title="Missing Permissions",
                description="You need **Manage Server** permission to configure greetings.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.followup.send(view=perm_view)
            return

        db = await self._get_db()
        if not db:
            await interaction.followup.send("Database service unavailable.")
            return

        g_config = await db.get_greetings_config(interaction.guild.id)

        # Open main dashboard overview
        dashboard = GreetingMainDashboardView(self.bot, interaction.user.id, interaction.guild, g_config)
        await interaction.followup.send(view=dashboard)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        db = await self._get_db()
        if not db:
            return

        g_config = await db.get_greetings_config(member.guild.id)
        join_channel_id = g_config.get("join_channel_id")
        
        # Apply Auto-Roles immediately if configured
        auto_roles = g_config.get("auto_roles", [])
        if auto_roles:
            roles_to_add = [member.guild.get_role(rid) for rid in auto_roles if member.guild.get_role(rid)]
            if roles_to_add:
                try:
                    await member.add_roles(*roles_to_add, reason="Dexel Greetings Immediate Auto-Role")
                except Exception:
                    pass

        # Schedule Delayed Auto-Roles if configured
        delayed_roles = g_config.get("delayed_auto_roles", [])
        delay_sec = g_config.get("delayed_role_delay_sec", 0)
        if delayed_roles and delay_sec > 0:
            asyncio.create_task(self._apply_delayed_roles(member, delayed_roles, delay_sec))

        if not join_channel_id:
            return

        channel = member.guild.get_channel(join_channel_id)
        if channel is None:
            try:
                channel = await member.guild.fetch_channel(join_channel_id)
            except (discord.NotFound, discord.HTTPException):
                return

        # Inviter resolution
        inviter_user, inviter_invites = await self.invite_tracker.resolve_inviter(member, db)

        # Resolve dynamic placeholders
        placeholders = resolve_greeting_placeholders(
            member=member,
            guild=member.guild,
            inviter_user=inviter_user,
            inviter_invites=inviter_invites,
        )

        # Build Message Text
        msg_template = g_config.get("join_message") or config.DEFAULT_JOIN_MESSAGE
        msg_text = apply_placeholders(msg_template, placeholders)

        # Image Card Rendering
        accent_color_hex = g_config.get("join_accent_color", "#5865F2")
        accent_color = self._hex_to_color(accent_color_hex, COLOR_DEFAULT)

        file: Optional[discord.File] = None
        try:
            buf = await asyncio.wait_for(
                self.image_gen.generate_greeting_card(member, accent_color=accent_color_hex),
                timeout=5.0,
            )
            file = discord.File(buf, filename="welcome.png")
        except Exception:
            pass

        # Ping Mode & Formatting
        ping_mode = g_config.get("join_ping_mode", "outside")
        join_format = g_config.get("join_format", "basic")

        sent_msg: Optional[discord.Message] = None

        if join_format == "embed":
            embed_desc = msg_text
            content_str = member.mention if ping_mode == "outside" else None

            if ping_mode == "inside" and member.mention not in embed_desc:
                embed_desc = f"{member.mention}\n\n{embed_desc}"

            embed = discord.Embed(
                title=f"Welcome to {member.guild.name}!",
                description=embed_desc,
                color=accent_color,
            )
            if file:
                embed.set_image(url="attachment://welcome.png")
            embed.set_footer(text=f"{member.guild.name} • {placeholders['member_count_ordinal']} Member")

            if isinstance(channel, (discord.TextChannel, discord.Thread)):
                if file:
                    sent_msg = await channel.send(content=content_str, embed=embed, file=file)
                else:
                    sent_msg = await channel.send(content=content_str, embed=embed)
        else:
            # Basic text message format
            content_prefix = f"{member.mention} " if ping_mode == "outside" else ""
            final_content = f"{content_prefix}{msg_text}"
            if isinstance(channel, (discord.TextChannel, discord.Thread)):
                if file:
                    sent_msg = await channel.send(content=final_content, file=file)
                else:
                    sent_msg = await channel.send(content=final_content)

        # Auto-deletion handling
        auto_delete_sec = g_config.get("join_auto_delete_sec", 0)
        if sent_msg and auto_delete_sec > 0:
            asyncio.create_task(self._auto_delete_message(sent_msg, auto_delete_sec))

    async def _apply_delayed_roles(self, member: discord.Member, role_ids: list, delay_sec: int) -> None:
        await asyncio.sleep(delay_sec)
        try:
            roles = [member.guild.get_role(rid) for rid in role_ids if member.guild.get_role(rid)]
            if roles:
                await member.add_roles(*roles, reason=f"Dexel Greetings Delayed Auto-Role ({delay_sec}s)")
        except Exception:
            pass

    async def _auto_delete_message(self, message: discord.Message, delay_sec: int) -> None:
        await asyncio.sleep(delay_sec)
        try:
            await message.delete()
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        db = await self._get_db()
        if not db:
            return

        g_config = await db.get_greetings_config(member.guild.id)
        leave_channel_id = g_config.get("leave_channel_id")
        if not leave_channel_id:
            return

        channel = member.guild.get_channel(leave_channel_id)
        if channel is None:
            try:
                channel = await member.guild.fetch_channel(leave_channel_id)
            except (discord.NotFound, discord.HTTPException):
                return

        # Resolve dynamic placeholders
        placeholders = resolve_greeting_placeholders(member=member, guild=member.guild)

        leave_msg_template = g_config.get("leave_message") or config.DEFAULT_LEAVE_MESSAGE
        msg_text = apply_placeholders(leave_msg_template, placeholders)

        accent_color_hex = g_config.get("leave_accent_color", "#ED4245")
        accent_color = self._hex_to_color(accent_color_hex, COLOR_DEFAULT)

        file: Optional[discord.File] = None
        try:
            buf = await asyncio.wait_for(
                self.image_gen.generate_greeting_card(member, accent_color=accent_color_hex),
                timeout=5.0,
            )
            file = discord.File(buf, filename="left.png")
        except Exception:
            pass

        leave_format = g_config.get("leave_format", "basic")

        if leave_format == "embed":
            embed = discord.Embed(
                title=f"Goodbye from {member.guild.name}",
                description=msg_text,
                color=accent_color,
            )
            if file:
                embed.set_image(url="attachment://left.png")
            embed.set_footer(text=f"{member.guild.name} • Member #{placeholders['member_count']}")

            if isinstance(channel, (discord.TextChannel, discord.Thread)):
                if file:
                    await channel.send(embed=embed, file=file)
                else:
                    await channel.send(embed=embed)
        else:
            if isinstance(channel, (discord.TextChannel, discord.Thread)):
                if file:
                    await channel.send(content=msg_text, file=file)
                else:
                    await channel.send(content=msg_text)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Greeting(bot))