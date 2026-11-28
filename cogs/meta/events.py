import logging
from typing import Optional
import discord
from discord import app_commands
from discord.ext import commands

from config import config
from utils.decorators import require_bot_in_guild
from utils.ui import (
    Secrecy,
    create_card,
    create_v2_card_view,
    ModernV2LayoutView,
    COLOR_DEFAULT,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)

logger = logging.getLogger("dexel.events")

async def generate_guild_invite(guild: discord.Guild) -> Optional[str]:
    """Safely fetch an existing invite or generate a new invite link for a guild."""
    # 1. Try vanity invite if server has vanity feature
    if "VANITY_URL" in guild.features:
        try:
            vanity = await guild.vanity_invite()
            if vanity and vanity.url:
                return vanity.url
        except Exception:
            pass

    # 2. Try fetching existing invites (requires Manage Guild)
    me = guild.me
    if me and me.guild_permissions.manage_guild:
        try:
            invites = await guild.invites()
            if invites:
                return invites[0].url
        except Exception:
            pass

    # 3. Try creating a new invite in accessible text channels
    for channel in guild.text_channels:
        perms = channel.permissions_for(me)
        if perms.create_instant_invite:
            try:
                invite = await channel.create_invite(
                    max_age=0,
                    max_uses=0,
                    reason="Dexel Guild Join Logger",
                )
                return invite.url
            except Exception:
                continue

    return None

async def get_guild_log_channel(bot: commands.Bot) -> Optional[discord.abc.Messageable]:
    """Fetch the configured guild join/leave audit log channel."""
    channel_id = config.GUILD_LOG_CHANNEL_ID
    channel = bot.get_channel(channel_id)
    if not channel:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception as e:
            logger.error(f"Failed to fetch guild log channel ({channel_id}): {e}")
            return None
    if isinstance(channel, (discord.TextChannel, discord.Thread)):
        return channel
    return None

def build_rich_guild_join_view(bot: commands.Bot, guild: discord.Guild, invite_url: Optional[str] = None) -> ModernV2LayoutView:
    """Construct an exhaustive, comprehensive join log Components V2 card with server metadata."""
    from utils.ui import EMOJI_REPLY, EMOJI_REPLYCONT

    guild_name = getattr(guild, "name", "Unknown Server")
    guild_id = getattr(guild, "id", "Unknown ID")
    guild_desc = getattr(guild, "description", None) or "*No server description provided.*"

    thumb_url = None
    try:
        if getattr(guild, "icon", None):
            thumb_url = guild.icon.url
    except Exception:
        pass

    fields = []

    # 1. Server Info
    try:
        created_at = getattr(guild, "created_at", None)
        created_str = f"<t:{int(created_at.timestamp())}:F> (<t:{int(created_at.timestamp())}:R>)" if created_at else "Unknown"
        locale_str = getattr(guild, "preferred_locale", "Unknown")
        fields.append((
            "Server Information",
            (
                f"{EMOJI_REPLYCONT} **Name**: `{guild_name}`\n"
                f"{EMOJI_REPLYCONT} **ID**: `{guild_id}`\n"
                f"{EMOJI_REPLYCONT} **Created**: {created_str}\n"
                f"{EMOJI_REPLY} **Preferred Locale**: `{locale_str}`"
            ),
            False,
        ))
    except Exception as e:
        logger.debug(f"Error extracting server info in join card: {e}")

    # 2. Owner Info
    try:
        owner = getattr(guild, "owner", None)
        owner_id = getattr(guild, "owner_id", None)
        owner_created = f"<t:{int(owner.created_at.timestamp())}:R>" if (owner and getattr(owner, "created_at", None)) else "N/A"
        owner_name = f"`{owner}`" if owner else "Unknown"
        fields.append((
            "Server Owner",
            (
                f"{EMOJI_REPLYCONT} **User**: {owner_name} (<@{owner_id}>)\n"
                f"{EMOJI_REPLYCONT} **ID**: `{owner_id}`\n"
                f"{EMOJI_REPLY} **Account Age**: {owner_created}"
            ),
            True,
        ))
    except Exception as e:
        logger.debug(f"Error extracting owner info in join card: {e}")

    # 3. Member Breakdown
    try:
        total_members = getattr(guild, "member_count", None) or len(getattr(guild, "members", []))
        cached_members = getattr(guild, "members", [])
        humans = sum(1 for m in cached_members if not getattr(m, "bot", False)) if cached_members else total_members
        bots = sum(1 for m in cached_members if getattr(m, "bot", False)) if cached_members else 0
        fields.append((
            "Member Stats",
            (
                f"{EMOJI_REPLYCONT} **Total Members**: `{total_members:,}`\n"
                f"{EMOJI_REPLYCONT} **Humans**: `{humans:,}`\n"
                f"{EMOJI_REPLY} **Bots**: `{bots:,}`"
            ),
            True,
        ))
    except Exception as e:
        logger.debug(f"Error extracting member stats in join card: {e}")

    # 4. Channels Breakdown
    try:
        text_count = len(getattr(guild, "text_channels", []))
        voice_count = len(getattr(guild, "voice_channels", []))
        stage_count = len(getattr(guild, "stage_channels", []))
        forum_count = len(getattr(guild, "forum_channels", []))
        category_count = len(getattr(guild, "categories", []))
        total_channels = len(getattr(guild, "channels", []))
        fields.append((
            "Channel Structure",
            (
                f"{EMOJI_REPLYCONT} **Total Channels**: `{total_channels}`\n"
                f"{EMOJI_REPLYCONT} **Text**: `{text_count}` | **Voice**: `{voice_count}`\n"
                f"{EMOJI_REPLYCONT} **Stage**: `{stage_count}` | **Forum**: `{forum_count}`\n"
                f"{EMOJI_REPLY} **Categories**: `{category_count}`"
            ),
            True,
        ))
    except Exception as e:
        logger.debug(f"Error extracting channel structure in join card: {e}")

    # 5. Boost & Security
    try:
        boost_tier = getattr(guild, "premium_tier", 0)
        boost_count = getattr(guild, "premium_subscription_count", 0) or 0
        verif_level = str(getattr(guild, "verification_level", "Unknown")).capitalize()
        content_filter = str(getattr(guild, "explicit_content_filter", "Unknown")).capitalize()
        mfa_level = "2FA Required" if getattr(guild, "mfa_level", 0) else "Standard"
        fields.append((
            "Security & Boosts",
            (
                f"{EMOJI_REPLYCONT} **Boost Level**: `Tier {boost_tier}` ({boost_count} Boosts)\n"
                f"{EMOJI_REPLYCONT} **Verification**: `{verif_level}`\n"
                f"{EMOJI_REPLYCONT} **Content Filter**: `{content_filter}`\n"
                f"{EMOJI_REPLY} **2FA Level**: `{mfa_level}`"
            ),
            True,
        ))
    except Exception as e:
        logger.debug(f"Error extracting security/boosts in join card: {e}")

    # 6. Roles & Emojis
    try:
        roles_count = len(getattr(guild, "roles", []))
        emojis_count = len(getattr(guild, "emojis", []))
        stickers_count = len(getattr(guild, "stickers", [])) if hasattr(guild, "stickers") else 0
        fields.append((
            "Assets & Roles",
            (
                f"{EMOJI_REPLYCONT} **Roles**: `{roles_count}`\n"
                f"{EMOJI_REPLYCONT} **Custom Emojis**: `{emojis_count}`\n"
                f"{EMOJI_REPLY} **Custom Stickers**: `{stickers_count}`"
            ),
            True,
        ))
    except Exception as e:
        logger.debug(f"Error extracting assets/roles in join card: {e}")

    # 7. Bot Permissions Summary
    try:
        me = getattr(guild, "me", None)
        if me:
            perms = me.guild_permissions
            is_admin = "Yes (Full Admin)" if perms.administrator else "No"
            key_perms = []
            if perms.manage_guild:
                key_perms.append("Manage Guild")
            if perms.manage_channels:
                key_perms.append("Manage Channels")
            if perms.manage_roles:
                key_perms.append("Manage Roles")
            if perms.kick_members or perms.ban_members:
                key_perms.append("Moderation (Kick/Ban)")
            if perms.manage_messages:
                key_perms.append("Manage Messages")
            if perms.create_instant_invite:
                key_perms.append("Create Invites")
            perms_str = ", ".join(key_perms) if key_perms else "Standard Chat Permissions"
            fields.append((
                "Bot Permissions Granted",
                f"{EMOJI_REPLYCONT} **Administrator**: {is_admin}\n{EMOJI_REPLY} **Key Access**: `{perms_str}`",
                False,
            ))
    except Exception as e:
        logger.debug(f"Error extracting permissions in join card: {e}")

    # 8. Server Features
    try:
        features = getattr(guild, "features", [])
        if features:
            features_str = ", ".join(f"`{f}`" for f in sorted(features)[:12])
            if len(features) > 12:
                features_str += f" *(+{len(features) - 12} more)*"
            fields.append(("Server Features", features_str, False))
    except Exception as e:
        logger.debug(f"Error extracting features in join card: {e}")

    # 9. Invite Link
    if invite_url:
        fields.append(("Guild Invite Link", f"[**Click to Join Server**]({invite_url})\n`{invite_url}`", False))
    else:
        fields.append(("Guild Invite Link", "*Missing Create Invite / View permissions*", False))

    # 10. Global Footers
    footer_text = "Dexel Server Audit Log"
    try:
        total_guilds = len(bot.guilds)
        total_users = sum(getattr(g, "member_count", 0) or 0 for g in bot.guilds if isinstance(getattr(g, "member_count", None), int))
        footer_text = f"Total Servers: {total_guilds:,} • Total Users: {total_users:,}"
    except Exception:
        pass

    return create_v2_card_view(
        title="Bot Added to New Server",
        description=guild_desc,
        fields=fields,
        footer=footer_text,
        thumbnail_url=thumb_url,
        accent_color=COLOR_DEFAULT,
    )

build_rich_guild_join_embed = build_rich_guild_join_view

def build_rich_guild_remove_view(bot: commands.Bot, guild: discord.Guild) -> ModernV2LayoutView:
    """Construct an exhaustive, comprehensive removal log Components V2 card with server metadata."""
    from utils.ui import EMOJI_REPLY, EMOJI_REPLYCONT

    guild_name = getattr(guild, "name", "Unknown Server")
    guild_id = getattr(guild, "id", "Unknown ID")
    guild_desc = getattr(guild, "description", None) or "*No server description provided.*"

    thumb_url = None
    try:
        if getattr(guild, "icon", None):
            thumb_url = guild.icon.url
    except Exception:
        pass

    fields = []

    # 1. Server Info
    try:
        created_at = getattr(guild, "created_at", None)
        created_str = f"<t:{int(created_at.timestamp())}:F> (<t:{int(created_at.timestamp())}:R>)" if created_at else "Unknown"
        locale_str = getattr(guild, "preferred_locale", "Unknown")
        fields.append((
            "Server Information",
            (
                f"{EMOJI_REPLYCONT} **Name**: `{guild_name}`\n"
                f"{EMOJI_REPLYCONT} **ID**: `{guild_id}`\n"
                f"{EMOJI_REPLYCONT} **Created**: {created_str}\n"
                f"{EMOJI_REPLY} **Preferred Locale**: `{locale_str}`"
            ),
            False,
        ))
    except Exception as e:
        logger.debug(f"Error extracting server info in remove card: {e}")

    # 2. Owner Info
    try:
        owner = getattr(guild, "owner", None)
        owner_id = getattr(guild, "owner_id", None)
        owner_created = f"<t:{int(owner.created_at.timestamp())}:R>" if (owner and getattr(owner, "created_at", None)) else "N/A"
        owner_name = f"`{owner}`" if owner else "Unknown"
        fields.append((
            "Server Owner",
            (
                f"{EMOJI_REPLYCONT} **User**: {owner_name} (<@{owner_id}>)\n"
                f"{EMOJI_REPLYCONT} **ID**: `{owner_id}`\n"
                f"{EMOJI_REPLY} **Account Age**: {owner_created}"
            ),
            True,
        ))
    except Exception as e:
        logger.debug(f"Error extracting owner info in remove card: {e}")

    # 3. Member Breakdown
    try:
        total_members = getattr(guild, "member_count", None) or len(getattr(guild, "members", []))
        cached_members = getattr(guild, "members", [])
        humans = sum(1 for m in cached_members if not getattr(m, "bot", False)) if cached_members else total_members
        bots = sum(1 for m in cached_members if getattr(m, "bot", False)) if cached_members else 0
        fields.append((
            "Member Stats Lost",
            (
                f"{EMOJI_REPLYCONT} **Total Members**: `{total_members:,}`\n"
                f"{EMOJI_REPLYCONT} **Humans**: `{humans:,}`\n"
                f"{EMOJI_REPLY} **Bots**: `{bots:,}`"
            ),
            True,
        ))
    except Exception as e:
        logger.debug(f"Error extracting member stats in remove card: {e}")

    # 4. Channels Breakdown
    try:
        text_count = len(getattr(guild, "text_channels", []))
        voice_count = len(getattr(guild, "voice_channels", []))
        stage_count = len(getattr(guild, "stage_channels", []))
        forum_count = len(getattr(guild, "forum_channels", []))
        category_count = len(getattr(guild, "categories", []))
        total_channels = len(getattr(guild, "channels", []))
        fields.append((
            "Channel Structure",
            (
                f"{EMOJI_REPLYCONT} **Total Channels**: `{total_channels}`\n"
                f"{EMOJI_REPLYCONT} **Text**: `{text_count}` | **Voice**: `{voice_count}`\n"
                f"{EMOJI_REPLYCONT} **Stage**: `{stage_count}` | **Forum**: `{forum_count}`\n"
                f"{EMOJI_REPLY} **Categories**: `{category_count}`"
            ),
            True,
        ))
    except Exception as e:
        logger.debug(f"Error extracting channel structure in remove card: {e}")

    # 5. Boost & Security
    try:
        boost_tier = getattr(guild, "premium_tier", 0)
        boost_count = getattr(guild, "premium_subscription_count", 0) or 0
        verif_level = str(getattr(guild, "verification_level", "Unknown")).capitalize()
        content_filter = str(getattr(guild, "explicit_content_filter", "Unknown")).capitalize()
        mfa_level = "2FA Required" if getattr(guild, "mfa_level", 0) else "Standard"
        fields.append((
            "Security & Boosts",
            (
                f"{EMOJI_REPLYCONT} **Boost Level**: `Tier {boost_tier}` ({boost_count} Boosts)\n"
                f"{EMOJI_REPLYCONT} **Verification**: `{verif_level}`\n"
                f"{EMOJI_REPLYCONT} **Content Filter**: `{content_filter}`\n"
                f"{EMOJI_REPLY} **2FA Level**: `{mfa_level}`"
            ),
            True,
        ))
    except Exception as e:
        logger.debug(f"Error extracting security/boosts in remove card: {e}")

    # 6. Roles & Emojis
    try:
        roles_count = len(getattr(guild, "roles", []))
        emojis_count = len(getattr(guild, "emojis", []))
        stickers_count = len(getattr(guild, "stickers", [])) if hasattr(guild, "stickers") else 0
        fields.append((
            "Assets & Roles",
            (
                f"{EMOJI_REPLYCONT} **Roles**: `{roles_count}`\n"
                f"{EMOJI_REPLYCONT} **Custom Emojis**: `{emojis_count}`\n"
                f"{EMOJI_REPLY} **Custom Stickers**: `{stickers_count}`"
            ),
            True,
        ))
    except Exception as e:
        logger.debug(f"Error extracting assets/roles in remove card: {e}")

    # 7. Server Features
    try:
        features = getattr(guild, "features", [])
        if features:
            features_str = ", ".join(f"`{f}`" for f in sorted(features)[:12])
            if len(features) > 12:
                features_str += f" *(+{len(features) - 12} more)*"
            fields.append(("Server Features", features_str, False))
    except Exception as e:
        logger.debug(f"Error extracting features in remove card: {e}")

    # 8. Global Footers
    footer_text = "Dexel Server Audit Log"
    try:
        total_guilds = len(bot.guilds)
        total_users = sum(getattr(g, "member_count", 0) or 0 for g in bot.guilds if isinstance(getattr(g, "member_count", None), int))
        footer_text = f"Total Servers: {total_guilds:,} • Total Users: {total_users:,}"
    except Exception:
        pass

    return create_v2_card_view(
        title="Bot Removed from Server",
        description=guild_desc,
        fields=fields,
        footer=footer_text,
        thumbnail_url=thumb_url,
        accent_color=COLOR_DEFAULT,
    )

build_rich_guild_remove_embed = build_rich_guild_remove_view

class ModernWelcomeView(ModernV2LayoutView):
    """Welcome post sent to a server's main channel when Dexel joins. Link buttons only, so nothing breaks after a
    restart (no custom_id callbacks to re-register)."""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay(
            "### Hi, I'm Dexel\n"
            f"{EMOJI_REPLYCONT} Admins: run `/dashboard` to turn modules on and manage them.\n"
            f"{EMOJI_REPLYCONT} Give me an AI chat channel with `/ai config`.\n"
            f"{EMOJI_REPLY} See everything I can do with `/help`."
        ))
        row = discord.ui.ActionRow()
        if getattr(config, "DOCS_URL", None):
            row.add_item(discord.ui.Button(label="Documentation", style=discord.ButtonStyle.link, url=config.DOCS_URL))
        if config.GUILD_INVITE_LINK:
            row.add_item(discord.ui.Button(label="Support Server", style=discord.ButtonStyle.link, url=config.GUILD_INVITE_LINK))
        if row.children:
            container.add_item(row)
        self.add_item(container)


def find_welcome_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    """
    Intelligently select the best channel to post the bot welcome/getting started message.
    """
    me = guild.me
    if not me:
        return None

    perms_check = lambda c: c.permissions_for(me).send_messages and c.permissions_for(me).embed_links

    # 1. Look for 'general' channel
    for ch in guild.text_channels:
        if ch.name.lower() in ("general", "general-chat", "general-talk", "main-chat") and perms_check(ch):
            return ch

    # 2. System channel
    if guild.system_channel and perms_check(guild.system_channel):
        return guild.system_channel

    # 3. Keyword matches
    keywords = ("main", "chat", "lounge", "welcome", "bot-commands", "bots", "commands")
    for kw in keywords:
        for ch in guild.text_channels:
            if kw in ch.name.lower() and perms_check(ch):
                return ch

    # 4. Public updates
    if guild.public_updates_channel and perms_check(guild.public_updates_channel):
        return guild.public_updates_channel

    # 5. First permitted text channel
    for ch in guild.text_channels:
        if perms_check(ch):
            return ch

    return None

def build_bot_welcome_embed(bot: commands.Bot, guild: discord.Guild) -> discord.Embed:
    """Construct a modern, sleek Rythm-style welcome card for Dexel."""
    bot_name = bot.user.name if bot.user else "Dexel"
    avatar_url = bot.user.display_avatar.url if (bot.user and bot.user.display_avatar) else None
    return create_card(
        title=f"Welcome to {bot_name}",
        subtitle="The all-in-one AI assistant, moderation engine, and community hub.",
        description="Click below to explore interactive setup guides.",
        thumbnail_url=avatar_url,
        footer=f"Dexel • Setup for {guild.name}",
        include_divider=True,
        color=COLOR_DEFAULT,
    )

# Backward compatibility aliases
build_welcome_embed = build_bot_welcome_embed
build_onboarding_embed = build_bot_welcome_embed

def build_owner_dm_embed(bot: commands.Bot, guild: discord.Guild) -> discord.Embed:
    """Construct a clean, modern DM card for the server owner."""
    bot_name = bot.user.name if bot.user else "Dexel"
    avatar_url = bot.user.display_avatar.url if (bot.user and bot.user.display_avatar) else None
    return create_card(
        title=f"Welcome to {bot_name}",
        subtitle=f"Dexel was just added to **{guild.name}**.",
        description=(
            f"{EMOJI_REPLYCONT} Ensure Dexel has permission to **View Channels**, **Send Messages**, and **Embed Links**.\n"
            f"{EMOJI_REPLY} Click below to configure your server modules."
        ),
        thumbnail_url=avatar_url,
        footer=f"Dexel • Server ID: {guild.id}",
        include_divider=True,
        color=COLOR_DEFAULT,
    )

class Events(commands.Cog):
    """Server event listeners, onboarding flows, and owner tools."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.secret = Secrecy()

    @app_commands.command(name="embed", description="Send a custom card (Owner only)")
    @require_bot_in_guild()
    @app_commands.describe(title="The card title", description="The card description")
    async def embed(self, interaction: discord.Interaction, title: str, description: str) -> None:
        if self.secret.usercheck(interaction.user):
            view = create_v2_card_view(title=title, description=description, accent_color=COLOR_DEFAULT)
            await interaction.response.send_message(view=view)
        else:
            await interaction.response.send_message("Only the bot owner can use this command.", ephemeral=True)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        """Handle full onboarding when Dexel is added to a new guild."""
        logger.info(f"Joined new guild: {getattr(guild, 'name', 'Unknown')} ({getattr(guild, 'id', 'Unknown')}) with {getattr(guild, 'member_count', 0)} members.")

        # 1. Attempt to generate an invite link
        invite_url = None
        try:
            invite_url = await generate_guild_invite(guild)
        except Exception as inv_err:
            logger.debug(f"Error generating guild invite: {inv_err}")

        # 2. Dispatch rich log Components V2 card to the configured bot log channel
        log_channel = await get_guild_log_channel(self.bot)
        if log_channel:
            try:
                log_view = build_rich_guild_join_view(self.bot, guild, invite_url=invite_url)
                await log_channel.send(view=log_view)
            except Exception as log_err:
                logger.error(f"Failed to send rich guild join log: {log_err}", exc_info=True)
                try:
                    fallback_view = create_v2_card_view(
                        title="Bot Added to New Server",
                        description=(
                            f"{EMOJI_REPLYCONT} **Server**: `{getattr(guild, 'name', 'Unknown')}` (`{getattr(guild, 'id', 'Unknown')}`)\n"
                            f"{EMOJI_REPLYCONT} **Members**: `{getattr(guild, 'member_count', 'Unknown')}`\n"
                            f"{EMOJI_REPLY} **Invite**: {invite_url or '*None*'}"
                        ),
                        accent_color=COLOR_DEFAULT,
                    )
                    await log_channel.send(view=fallback_view)
                except Exception as fallback_err:
                    logger.error(f"Failed even fallback guild join log: {fallback_err}", exc_info=True)

        # 3. Send onboarding welcome message to #general or appropriate fallback channel
        try:
            target_channel = find_welcome_channel(guild)
            if target_channel:
                welcome_view = ModernWelcomeView()
                await target_channel.send(view=welcome_view)
                logger.info(f"Sent welcome message to #{target_channel.name} ({target_channel.id}) in {guild.name}.")
        except Exception as chan_err:
            logger.warning(f"Could not send welcome message to channel: {chan_err}")

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """Handle logging when Dexel is removed from a guild."""
        logger.info(f"Removed from guild: {getattr(guild, 'name', 'Unknown')} ({getattr(guild, 'id', 'Unknown')}).")
        
        log_channel = await get_guild_log_channel(self.bot)
        if not log_channel:
            return

        try:
            remove_view = build_rich_guild_remove_view(self.bot, guild)
            await log_channel.send(view=remove_view)
        except Exception as e:
            logger.error(f"Failed to send rich guild remove log: {e}", exc_info=True)
            try:
                fallback_view = create_v2_card_view(
                    title="Bot Removed from Server",
                    description=(
                        f"{EMOJI_REPLYCONT} **Server**: `{getattr(guild, 'name', 'Unknown')}` (`{getattr(guild, 'id', 'Unknown')}`)\n"
                        f"{EMOJI_REPLY} **Members Lost**: `{getattr(guild, 'member_count', 'Unknown')}`"
                    ),
                    accent_color=COLOR_DEFAULT,
                )
                await log_channel.send(view=fallback_view)
            except Exception as fallback_err:
                logger.error(f"Failed even fallback guild remove log: {fallback_err}", exc_info=True)

async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Events(bot))
