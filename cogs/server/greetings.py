import asyncio
import io
from datetime import datetime, timezone, timedelta
import logging
import time
import traceback
from typing import Optional, Any, Dict, Tuple
import discord
from discord import app_commands
from discord.ext import commands

from config import config
from utils.command_gate import CommandGate
from utils.decorators import require_bot_in_guild
from utils.permissions import check as perm_check
from utils.rate_limiter import command_cooldown
from utils.invite_tracker import InviteTracker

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

    server_icon_url = f"[Server icon]({target_guild.icon.url})" if target_guild.icon else ""
    boost_count = str(getattr(target_guild, "premium_subscription_count", 0) or 0)
    boost_tier = f"Level {getattr(target_guild, 'premium_tier', 0)}"

    return {
        "mention": member.mention,
        "username": member.name,
        "display_name": member.display_name,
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


SIDE_NAMES = {"join": "Welcome", "leave": "Goodbye", "dm": "Welcome DM"}
# Wording used when a part was never edited (None). An edited part that was cleared ("") shows nothing.
DEFAULT_TEXT = {
    "join": "Welcome to **{server}**, {mention}!",
    "leave": "**{display_name}** left **{server}**.",
    "dm": "Welcome to **{server}**, {display_name}!",
}
PICTURE_TIMEOUT = 8.0
AVATAR_TIMEOUT = 4.0


def _part(cfg: Dict[str, Any], side: str, part: str, placeholders: Dict[str, str], limit: int) -> str:
    raw = cfg.get(f"{side}_{part}")
    if raw is None and part == "text":
        raw = DEFAULT_TEXT[side]
    return apply_placeholders(raw or "", placeholders).strip()[:limit]


def build_greeting_view(cfg: Dict[str, Any], side: str, placeholders: Dict[str, str],
                        picture: Optional[str] = None, test: bool = False) -> discord.ui.LayoutView:
    """The greeting card: the message line (mention inside), heading, text, the picture and a small line.

    Every part is optional; the card is never empty (it falls back to the default message line)."""
    text = _part(cfg, side, "text", placeholders, 2000)
    title = _part(cfg, side, "title", placeholders, 256)
    footer = _part(cfg, side, "footer", placeholders, 500)
    # A V2 message holds at most 4000 characters of text in total: the body gets what the other parts leave.
    body_room = max(0, 3900 - len(text) - len(title) - len(footer))
    body = _part(cfg, side, "description", placeholders, min(3000, body_room))
    if not (text or title or body or picture):
        text = apply_placeholders(DEFAULT_TEXT[side], placeholders)
    container = discord.ui.Container()
    if text:
        container.add_item(discord.ui.TextDisplay(text))
    if title or body:
        container.add_item(discord.ui.TextDisplay("\n".join(x for x in (f"### {title}" if title else "", body) if x)))
    if picture:
        container.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{picture}")))
    small = " · ".join(x for x in (footer, "Test" if test else "") if x)
    if small:
        container.add_item(discord.ui.TextDisplay(f"-# {small}"))
    view = discord.ui.LayoutView()
    view.add_item(container)
    return view


async def avatar_bytes(member: Any) -> Optional[bytes]:
    try:
        asset = member.display_avatar.replace(size=256, static_format="png")
        return await asyncio.wait_for(asset.read(), timeout=AVATAR_TIMEOUT)
    except Exception:
        return None


async def greeting_picture(cfg: Dict[str, Any], side: str, member: Any,
                           avatar: Optional[bytes]) -> Optional[discord.File]:
    """The picture as a file, or None when it is off or couldn't be drawn (the card goes out without it)."""
    if not cfg.get(f"{side}_card_enabled", True):
        return None
    from utils import greeting_art

    guild = member.guild
    try:
        data = await asyncio.wait_for(
            greeting_art.render_card("leave" if side == "leave" else "join", avatar,
                                     member.display_name, guild.name, int(guild.member_count or 0)),
            timeout=PICTURE_TIMEOUT,
        )
    except Exception as e:
        logger.debug("Greeting picture failed for %s: %s", getattr(member, "id", "?"), e)
        return None
    name = {"join": "welcome.png", "leave": "goodbye.png", "dm": "welcome_dm.png"}[side]
    return discord.File(io.BytesIO(data), filename=name)


async def send_greeting(target: Any, member: Any, cfg: Dict[str, Any], side: str, placeholders: Dict[str, str],
                        avatar: Optional[bytes] = None, test: bool = False) -> Any:
    """Send the welcome ("join"), goodbye ("leave") or welcome DM ("dm") card to `target`. Discord errors propagate.

    The listeners and the panel's Test buttons both use it, so a test looks exactly like the real thing."""
    file = await greeting_picture(cfg, side, member, avatar)
    view = build_greeting_view(cfg, side, placeholders, file.filename if file else None, test=test)
    # Only the member the card is about can be pinged: names and other placeholders are member-written text.
    mentions = discord.AllowedMentions.none() if test else discord.AllowedMentions(
        everyone=False, roles=False, users=[member] if getattr(member, "id", None) else False)
    kwargs: Dict[str, Any] = {"view": view, "allowed_mentions": mentions}
    if file:
        kwargs["file"] = file
    return await target.send(**kwargs)


class Greeting(commands.Cog):
    """Modular Join and Leave Greetings configuration and processing cog."""

    CONFIG_CACHE_TTL: float = 60.0

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.invite_tracker: InviteTracker = getattr(bot, "invite_tracker", None) or InviteTracker()
        self._config_cache: Dict[int, Tuple[Dict[str, Any], float]] = {}
        self._background_tasks: set[asyncio.Task] = set()

    def invalidate_config_cache(self, guild_id: int) -> None:
        """Invalidate cached greetings configuration for a guild."""
        self._config_cache.pop(guild_id, None)
        if getattr(self.bot, "guild_registry", None):
            self.bot.guild_registry.invalidate(guild_id)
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
            cfg = await db.get_module_config("greetings", guild_id)
            self._config_cache[guild_id] = (cfg, now)
            return cfg
        except Exception as e:
            logger.error("Failed to fetch greetings config for guild %s: %s", guild_id, e)
            return None

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    @app_commands.command(name="greetings", description="Set up welcome and goodbye messages")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def greetings(self, interaction: discord.Interaction) -> None:
        """Open the greetings setup panel (public; results are sent ephemerally)."""
        from cogs.server.greetings_ui import GreetingsSetupPanel
        from utils.modules.panel import send_result

        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await send_result(interaction, "Run this in a server.", ok=False)
            return
        if not perm_check(interaction.user, "greetings", "commands", "greetings")[0]:
            await send_result(interaction, "You need **Manage Server** to set up greetings.", ok=False)
            return
        if not await self._get_db():
            await send_result(interaction, "The database is unavailable right now. Try again in a moment.", ok=False)
            return
        await GreetingsSetupPanel.open(interaction, self.bot)

    async def _post_channel(self, guild: discord.Guild, cfg: Dict[str, Any], key: str) -> Optional[Any]:
        """The channel saved under `key` when Dexel can post there. A deleted or closed channel is cleared."""
        cid = cfg.get(key)
        if not cid:
            return None
        channel = guild.get_channel(cid)
        if channel is None:
            try:
                channel = await guild.fetch_channel(cid)
            except (discord.NotFound, discord.Forbidden):
                logger.info("[Greetings] %s %s in guild %s is gone or hidden. Clearing.", key, cid, guild.id)
                await self._clear(guild.id, key)
                return None
            except discord.HTTPException:
                return None
        if not isinstance(channel, discord.abc.Messageable):
            return None
        perms = channel.permissions_for(guild.me)
        if not (perms.send_messages and perms.view_channel):
            logger.info("[Greetings] No send/view in %s %s (guild %s). Clearing.", key, cid, guild.id)
            await self._clear(guild.id, key)
            return None
        return channel

    async def _clear(self, guild_id: int, key: str) -> None:
        self.invalidate_config_cache(guild_id)
        db = await self._get_db()
        if db:
            try:
                await db.update_module_config("greetings", guild_id, **{key: None})
            except Exception as e:
                logger.warning("Could not clear %s for guild %s: %s", key, guild_id, e)

    async def _post(self, channel: Any, member: discord.Member, cfg: Dict[str, Any], side: str,
                    placeholders: Dict[str, str], avatar: Optional[bytes]) -> None:
        key = f"{side}_channel_id"
        try:
            await send_greeting(channel, member, cfg, side, placeholders, avatar)
        except (discord.NotFound, discord.Forbidden) as e:
            logger.warning("Greeting refused in guild %s channel %s (%s). Clearing.", member.guild.id, channel.id, e)
            await self._clear(member.guild.id, key)
        except discord.HTTPException as e:
            logger.warning("Greeting failed in guild %s channel %s: %s", member.guild.id, channel.id, e)

    async def _dm(self, member: discord.Member, cfg: Dict[str, Any], placeholders: Dict[str, str],
                  avatar: Optional[bytes]) -> None:
        """The welcome DM. Closed DMs (and any other refusal) are skipped quietly."""
        try:
            await send_greeting(member, member, cfg, "dm", placeholders, avatar)
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(member.guild.id, "greetings"):
                return

        g_config = await self._get_config(member.guild.id)
        if not g_config:
            return

        # Auto role first, with hierarchy and permission guards
        auto_role_id = g_config.get("auto_role_id")
        if auto_role_id and member.guild.me and member.guild.me.guild_permissions.manage_roles:
            role = member.guild.get_role(auto_role_id)
            if role and role < member.guild.me.top_role and not role.managed:
                try:
                    await member.add_roles(role, reason="Dexel Greetings auto role")
                except discord.Forbidden:
                    logger.warning("Missing permissions to give the auto role in guild %s", member.guild.id)
                except Exception as e:
                    logger.error("Auto role failed in guild %s: %s", member.guild.id, e, exc_info=True)

        channel = await self._post_channel(member.guild, g_config, "join_channel_id") \
            if g_config.get("join_enabled") else None
        dm = bool(g_config.get("dm_enabled")) and not member.bot
        if channel is None and not dm:
            return

        db = await self._get_db()
        inviter_user, inviter_invites = await self.invite_tracker.resolve_inviter(member, db)
        placeholders = resolve_greeting_placeholders(member, member.guild, inviter_user, inviter_invites)
        avatar = await avatar_bytes(member)
        jobs = []
        if channel is not None:
            jobs.append(self._post(channel, member, g_config, "join", placeholders, avatar))
        if dm:
            jobs.append(self._dm(member, g_config, placeholders, avatar))
        await asyncio.gather(*jobs)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(member.guild.id, "greetings"):
                return

        g_config = await self._get_config(member.guild.id)
        if not g_config or not g_config.get("leave_enabled"):
            return
        channel = await self._post_channel(member.guild, g_config, "leave_channel_id")
        if channel is None:
            return
        placeholders = resolve_greeting_placeholders(member=member, guild=member.guild)
        await self._post(channel, member, g_config, "leave", placeholders, await avatar_bytes(member))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Greeting(bot))