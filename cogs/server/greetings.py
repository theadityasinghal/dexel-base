import asyncio
from datetime import datetime, timezone, timedelta
import logging
import time
import traceback
from typing import Optional, Any, Dict, Tuple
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

logger = logging.getLogger("dexel.greetings")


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
    if not template:
        return ""
    text = template
    for key, val in placeholders.items():
        text = text.replace(f"{{{key}}}", str(val))
    return text


class Greeting(commands.Cog):
    """Modular Join and Leave Greetings configuration and processing cog."""

    CONFIG_CACHE_TTL: float = 60.0

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.image_gen = ImageGenerator()
        self.invite_tracker: InviteTracker = getattr(bot, "invite_tracker", None) or InviteTracker()
        self._config_cache: Dict[int, Tuple[Dict[str, Any], float]] = {}
        self._background_tasks: set[asyncio.Task] = set()

    def invalidate_config_cache(self, guild_id: int) -> None:
        """Invalidate cached greetings configuration for a guild."""
        self._config_cache.pop(guild_id, None)
        try:
            from utils.config_cache import ConfigCacheManager
            ConfigCacheManager.invalidate_guild(self.bot, guild_id, "greetings")
        except Exception:
            pass

    async def _get_config(self, guild_id: int) -> Optional[Dict[str, Any]]:
        now = time.monotonic()
        cached = self._config_cache.get(guild_id)
        if cached and (now - cached[1]) < self.CONFIG_CACHE_TTL:
            return cached[0]

        db = await self._get_db()
        if not db:
            return None

        try:
            cfg = await db.get_greetings_config(guild_id)
            self._config_cache[guild_id] = (cfg, now)
            return cfg
        except Exception as e:
            logger.error("Failed to fetch greetings config for guild %s: %s", guild_id, e)
            return None

    async def _get_db(self) -> Any:
        if hasattr(self.bot, "get_db"):
            return await self.bot.get_db()
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "supabase_db", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.supabase_db)
        return db

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            try:
                await self.invite_tracker.update_guild_cache(guild)
            except Exception as e:
                logger.debug("Failed initial invite cache update for guild %s: %s", guild.id, e)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        try:
            await self.invite_tracker.update_guild_cache(guild)
        except Exception as e:
            logger.debug("Failed invite cache update on guild join %s: %s", guild.id, e)

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite) -> None:
        if invite.guild and isinstance(invite.guild, discord.Guild):
            try:
                await self.invite_tracker.update_guild_cache(invite.guild)
            except Exception as e:
                logger.debug("Failed invite cache update on create for %s: %s", invite.guild.id, e)

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite) -> None:
        if invite.guild and isinstance(invite.guild, discord.Guild):
            try:
                await self.invite_tracker.update_guild_cache(invite.guild)
            except Exception as e:
                logger.debug("Failed invite cache update on delete for %s: %s", invite.guild.id, e)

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

        g_config = await self._get_config(interaction.guild.id)
        if g_config is None:
            await interaction.followup.send("Database service unavailable.")
            return

        # Open main dashboard overview
        dashboard = GreetingMainDashboardView(self.bot, interaction.user.id, interaction.guild, g_config)
        await interaction.followup.send(view=dashboard)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        g_config = await self._get_config(member.guild.id)
        if not g_config:
            return

        join_channel_id = g_config.get("join_channel_id")
        
        # Apply Auto-Roles immediately if configured with hierarchy and permission guards
        auto_roles = g_config.get("auto_roles", [])
        if auto_roles and member.guild.me and member.guild.me.guild_permissions.manage_roles:
            bot_top_role = member.guild.me.top_role
            roles_to_add = [
                r for rid in auto_roles
                if (r := member.guild.get_role(rid)) and r < bot_top_role and not r.managed
            ]
            if roles_to_add:
                try:
                    await member.add_roles(*roles_to_add, reason="Dexel Greetings Immediate Auto-Role")
                except discord.Forbidden:
                    logger.warning("Missing permissions to assign immediate auto-roles in guild %s (%s)", member.guild.name, member.guild.id)
                except Exception as e:
                    logger.error("Unexpected error assigning auto-roles in guild %s: %s", member.guild.id, e, exc_info=True)

        # Schedule Delayed Auto-Roles if configured
        delayed_roles = g_config.get("delayed_auto_roles", [])
        delay_sec = g_config.get("delayed_role_delay_sec", 0)
        if delayed_roles and delay_sec > 0:
            task = asyncio.create_task(self._apply_delayed_roles(member.guild.id, member.id, delayed_roles, delay_sec))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

        if not join_channel_id:
            return

        channel = member.guild.get_channel(join_channel_id)
        if channel is None:
            try:
                channel = await member.guild.fetch_channel(join_channel_id)
            except (discord.NotFound, discord.Forbidden):
                logger.info(f"[Greetings] Join channel {join_channel_id} in guild {member.guild.id} deleted/inaccessible (404/403). Clearing.")
                self.invalidate_config_cache(member.guild.id)
                db = await self._get_db()
                if db:
                    await db.update_greetings_config(member.guild.id, join_channel_id=None)
                return
            except discord.HTTPException:
                return

        if not isinstance(channel, discord.abc.Messageable):
            return

        perms = channel.permissions_for(member.guild.me)
        if not (perms.send_messages and perms.view_channel):
            logger.info(f"[Greetings] Missing send/view permissions in join channel {join_channel_id} in guild {member.guild.id}. Clearing.")
            self.invalidate_config_cache(member.guild.id)
            db = await self._get_db()
            if db:
                await db.update_greetings_config(member.guild.id, join_channel_id=None)
            return

        db = await self._get_db()

        # Inviter resolution
        inviter_user, inviter_invites = await self.invite_tracker.resolve_inviter(member, db)

        # Resolve dynamic placeholders
        placeholders = resolve_greeting_placeholders(
            member=member,
            guild=member.guild,
            inviter_user=inviter_user,
            inviter_invites=inviter_invites,
        )

        # Build Message Text with defensive truncation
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
        except Exception as e:
            logger.debug("Failed to generate join greeting card for %s: %s", member.id, e)

        # Ping Mode & Formatting
        ping_mode = g_config.get("join_ping_mode", "outside")
        join_format = g_config.get("join_format", "basic")

        allowed_mentions = discord.AllowedMentions.none() if ping_mode == "none" else discord.AllowedMentions(users=True, roles=False, everyone=False)

        sent_msg: Optional[discord.Message] = None

        try:
            if join_format == "embed":
                embed_desc = msg_text[:4096]
                content_str = member.mention if ping_mode == "outside" else None

                if ping_mode == "inside" and member.mention not in embed_desc:
                    embed_desc = f"{member.mention}\n\n{embed_desc}"[:4096]

                embed = discord.Embed(
                    title=f"Welcome to {member.guild.name[:200]}!",
                    description=embed_desc,
                    color=accent_color,
                )
                if file:
                    embed.set_image(url="attachment://welcome.png")
                embed.set_footer(text=f"{member.guild.name[:100]} • {placeholders['member_count_ordinal']} Member")

                if file:
                    sent_msg = await channel.send(content=content_str, embed=embed, file=file, allowed_mentions=allowed_mentions)
                else:
                    sent_msg = await channel.send(content=content_str, embed=embed, allowed_mentions=allowed_mentions)
            else:
                # Basic text message format
                content_prefix = (
                    f"{member.mention} "
                    if ping_mode == "outside" and not (
                        msg_text.startswith(member.mention)
                        or msg_text.startswith(f"<@{member.id}>")
                        or msg_text.startswith(f"<@!{member.id}>")
                    )
                    else ""
                )
                final_content = f"{content_prefix}{msg_text}"[:2000]
                if file:
                    sent_msg = await channel.send(content=final_content, file=file, allowed_mentions=allowed_mentions)
                else:
                    sent_msg = await channel.send(content=final_content, allowed_mentions=allowed_mentions)
        except (discord.NotFound, discord.Forbidden) as e:
            logger.warning("Failed to send welcome greeting in guild %s channel %s (404/403: %s). Clearing join channel.", member.guild.id, join_channel_id, e)
            self.invalidate_config_cache(member.guild.id)
            if db:
                await db.update_greetings_config(member.guild.id, join_channel_id=None)
        except discord.HTTPException as e:
            logger.warning("Failed to send welcome greeting in guild %s channel %s: %s", member.guild.id, join_channel_id, e)

        # Auto-deletion handling
        auto_delete_sec = g_config.get("join_auto_delete_sec", 0)
        if sent_msg and auto_delete_sec > 0:
            task = asyncio.create_task(self._auto_delete_message(sent_msg, auto_delete_sec))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

    async def _apply_delayed_roles(self, guild_id: int, member_id: int, role_ids: list, delay_sec: int) -> None:
        await asyncio.sleep(delay_sec)
        try:
            guild = self.bot.get_guild(guild_id)
            if not guild or not guild.me or not guild.me.guild_permissions.manage_roles:
                return
            member = guild.get_member(member_id)
            if not member:
                return
            bot_top_role = guild.me.top_role
            roles = [
                r for rid in role_ids
                if (r := guild.get_role(rid)) and r < bot_top_role and not r.managed
            ]
            if roles:
                await member.add_roles(*roles, reason=f"Dexel Greetings Delayed Auto-Role ({delay_sec}s)")
        except discord.Forbidden:
            logger.warning("Missing permissions to assign delayed auto-roles in guild %s", guild_id)
        except Exception as e:
            logger.error("Error assigning delayed auto-roles in guild %s: %s", guild_id, e, exc_info=True)

    async def _auto_delete_message(self, message: discord.Message, delay_sec: int) -> None:
        await asyncio.sleep(delay_sec)
        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden):
            pass
        except Exception as e:
            logger.debug("Error auto-deleting greeting message: %s", e)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        g_config = await self._get_config(member.guild.id)
        if not g_config:
            return

        leave_channel_id = g_config.get("leave_channel_id")
        if not leave_channel_id:
            return

        channel = member.guild.get_channel(leave_channel_id)
        if channel is None:
            try:
                channel = await member.guild.fetch_channel(leave_channel_id)
            except (discord.NotFound, discord.Forbidden):
                logger.info(f"[Greetings] Leave channel {leave_channel_id} in guild {member.guild.id} deleted/inaccessible (404/403). Clearing.")
                self.invalidate_config_cache(member.guild.id)
                db = await self._get_db()
                if db:
                    await db.update_greetings_config(member.guild.id, leave_channel_id=None)
                return
            except discord.HTTPException:
                return

        if not isinstance(channel, discord.abc.Messageable):
            return

        perms = channel.permissions_for(member.guild.me)
        if not (perms.send_messages and perms.view_channel):
            logger.info(f"[Greetings] Missing send/view permissions in leave channel {leave_channel_id} in guild {member.guild.id}. Clearing.")
            self.invalidate_config_cache(member.guild.id)
            db = await self._get_db()
            if db:
                await db.update_greetings_config(member.guild.id, leave_channel_id=None)
            return

        db = await self._get_db()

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
        except Exception as e:
            logger.debug("Failed to generate leave greeting card for %s: %s", member.id, e)

        leave_format = g_config.get("leave_format", "basic")
        leave_ping_mode = g_config.get("leave_ping_mode", "none")
        allowed_mentions = discord.AllowedMentions.none() if leave_ping_mode == "none" else discord.AllowedMentions(users=True, roles=False, everyone=False)

        try:
            if leave_format == "embed":
                embed_desc = msg_text[:4096]
                content_str = member.mention if leave_ping_mode == "outside" else None

                if leave_ping_mode == "inside" and member.mention not in embed_desc:
                    embed_desc = f"{member.mention}\n\n{embed_desc}"[:4096]

                embed = discord.Embed(
                    title=f"Goodbye from {member.guild.name[:200]}",
                    description=embed_desc,
                    color=accent_color,
                )
                if file:
                    embed.set_image(url="attachment://left.png")
                embed.set_footer(text=f"{member.guild.name[:100]} • Member #{placeholders['member_count']}")

                if file:
                    await channel.send(content=content_str, embed=embed, file=file, allowed_mentions=allowed_mentions)
                else:
                    await channel.send(content=content_str, embed=embed, allowed_mentions=allowed_mentions)
            else:
                content_prefix = (
                    f"{member.mention} "
                    if leave_ping_mode == "outside" and not (
                        msg_text.startswith(member.mention)
                        or msg_text.startswith(f"<@{member.id}>")
                        or msg_text.startswith(f"<@!{member.id}>")
                    )
                    else ""
                )
                final_content = f"{content_prefix}{msg_text}"[:2000]
                if file:
                    await channel.send(content=final_content, file=file, allowed_mentions=allowed_mentions)
                else:
                    await channel.send(content=final_content, allowed_mentions=allowed_mentions)
        except (discord.NotFound, discord.Forbidden) as e:
            logger.warning("Failed to send goodbye greeting in guild %s channel %s (404/403: %s). Clearing leave channel.", member.guild.id, leave_channel_id, e)
            self.invalidate_config_cache(member.guild.id)
            if db:
                await db.update_greetings_config(member.guild.id, leave_channel_id=None)
        except discord.HTTPException as e:
            logger.warning("Failed to send goodbye greeting in guild %s channel %s: %s", member.guild.id, leave_channel_id, e)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Greeting(bot))