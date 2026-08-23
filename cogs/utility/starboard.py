import logging
import time
from typing import Any, Dict, Optional, Set, Tuple

import discord
from discord import app_commands
from discord.ext import commands

from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.ui import (
    COLOR_DEFAULT,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    ModernV2LayoutView,
    create_v2_card_view,
)
from cogs.utility.starboard_ui import StarboardDashboardView

logger = logging.getLogger("dexel.starboard")

MEDAL_EMOJIS = ["🥇", "🥈", "🥉"]


class Starboard(commands.GroupCog, name="starboard", description="Dexel Starboard & Community Highlights"):
    """
    Advanced Starboard Cog for Dexel.
    Archives threshold-crossing messages to a dedicated channel as live-updating embeds
    and exposes a Components V2 Control Center plus engagement leaderboards.
    """

    CONFIG_CACHE_TTL = 30.0

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._config_cache: Dict[int, Tuple[Dict[str, Any], float]] = {}
        self._in_flight: Set[int] = set()

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    # =========================================================================
    # 1. CONFIG CACHE
    # =========================================================================

    def invalidate_config_cache(self, guild_id: int) -> None:
        self._config_cache.pop(guild_id, None)

    async def _get_config(self, guild_id: int) -> Optional[Dict[str, Any]]:
        cached = self._config_cache.get(guild_id)
        now = time.monotonic()
        if cached and (now - cached[1]) < self.CONFIG_CACHE_TTL:
            return cached[0]

        db = await self._get_db()
        if not db:
            return None

        cfg = await db.get_starboard_config(guild_id)
        self._config_cache[guild_id] = (cfg, now)
        return cfg

    # =========================================================================
    # 2. REACTION ENGINE
    # =========================================================================

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self._handle_reaction(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        await self._handle_reaction(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_clear_emoji(self, payload: discord.RawReactionClearEmojiEvent) -> None:
        await self._handle_clear(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent) -> None:
        await self._handle_clear(payload)

    async def _handle_reaction(self, payload: discord.RawReactionActionEvent) -> None:
        """Filter and dispatch a single reaction add/remove event."""
        if payload.guild_id is None or payload.user_id == self.bot.user.id:
            return

        cfg = await self._get_config(payload.guild_id)
        if not cfg or not cfg.get("enabled") or not cfg.get("channel_id"):
            return

        # Never star the starboard itself, ignored channels, or foreign emojis
        if payload.channel_id == cfg["channel_id"]:
            return
        if payload.channel_id in cfg.get("ignore_channels", []):
            return
        if str(payload.emoji) != cfg.get("star_emoji", "⭐"):
            return

        await self._process_message(payload.guild_id, payload.channel_id, payload.message_id, cfg)

    async def _handle_clear(self, payload) -> None:
        """Reaction clears drop the live count to zero for tracked messages."""
        if payload.guild_id is None:
            return

        cfg = await self._get_config(payload.guild_id)
        if not cfg or not cfg.get("enabled") or not cfg.get("channel_id"):
            return

        emoji = getattr(payload, "emoji", None)
        if emoji is not None and str(emoji) != cfg.get("star_emoji", "⭐"):
            return

        await self._process_message(payload.guild_id, payload.channel_id, payload.message_id, cfg)

    async def _process_message(self, guild_id: int, channel_id: int, message_id: int, cfg: Dict[str, Any]) -> None:
        """Core state machine: count stars, post on threshold crossing, keep embeds in sync."""
        if message_id in self._in_flight:
            return
        self._in_flight.add(message_id)
        try:
            db = await self._get_db()
            if not db:
                return

            channel = self.bot.get_channel(channel_id)
            if channel is None:
                channel = await self.bot.fetch_channel(channel_id)

            try:
                message = await channel.fetch_message(message_id)
            except (discord.NotFound, discord.Forbidden):
                # Original deleted or inaccessible — the embed snapshot stands
                return

            if message.author.bot and not cfg.get("allow_bots", False):
                return

            count = await self._count_stars(message, cfg)
            entry = await db.get_starboard_entry(message_id)

            if entry:
                if count != entry["star_count"]:
                    await db.update_starboard_count(message_id, count)
                    await self._sync_starboard_post(db, entry, message, count, cfg)
            elif count >= cfg.get("threshold", 3):
                await self._post_starboard_entry(db, message, count, cfg)
        except Exception:
            logger.exception(f"Error processing starboard reaction for message {message_id}")
        finally:
            self._in_flight.discard(message_id)

    async def _count_stars(self, message: discord.Message, cfg: Dict[str, Any]) -> int:
        """Count qualifying reactors (bots excluded, optional self-star exclusion)."""
        star_emoji = cfg.get("star_emoji", "⭐")
        reaction = None
        for r in message.reactions:
            if str(r.emoji) == star_emoji:
                reaction = r
                break
        if reaction is None:
            return 0

        allow_self = cfg.get("allow_self_star", True)
        count = 0
        async for user in reaction.users():
            if user.bot:
                continue
            if not allow_self and user.id == message.author.id:
                continue
            count += 1
        return count

    async def _sync_starboard_post(
        self,
        db: Any,
        entry: Dict[str, Any],
        message: discord.Message,
        count: int,
        cfg: Dict[str, Any],
    ) -> None:
        """Edit the live starboard embed; repost if it was deleted and still qualifies."""
        sb_channel_id = entry.get("starboard_channel_id") or cfg.get("channel_id")
        sb_message_id = entry.get("starboard_message_id")
        if not sb_channel_id or not sb_message_id:
            return

        channel = self.bot.get_channel(sb_channel_id)
        if channel is None:
            return

        try:
            sb_message = await channel.fetch_message(sb_message_id)
            await sb_message.edit(embed=self._build_embed(message, count, cfg))
        except discord.NotFound:
            # Starboard post was removed — repost if the message still qualifies
            if count >= cfg.get("threshold", 3):
                await self._post_starboard_entry(db, message, count, cfg)
        except (discord.Forbidden, discord.HTTPException):
            # Transient failure — leave mapping intact so the next event retries the edit
            pass

    async def _post_starboard_entry(self, db: Any, message: discord.Message, count: int, cfg: Dict[str, Any]) -> None:
        """Post a fresh starboard embed and persist the message mapping."""
        channel = self.bot.get_channel(cfg["channel_id"])
        if channel is None:
            return

        try:
            sb_message = await channel.send(embed=self._build_embed(message, count, cfg))
        except discord.HTTPException:
            logger.warning(f"Failed to post starboard embed for message {message.id}")
            return

        await db.upsert_starboard_entry(
            guild_id=cfg["guild_id"],
            channel_id=message.channel.id,
            message_id=message.id,
            author_id=message.author.id,
            starboard_channel_id=sb_message.channel.id,
            starboard_message_id=sb_message.id,
            star_count=count,
        )

    def _build_embed(self, message: discord.Message, count: int, cfg: Dict[str, Any]) -> discord.Embed:
        """Classic starboard embed: author block, content snapshot, image, jump link."""
        star_emoji = cfg.get("star_emoji", "⭐")
        author = message.author
        channel_name = getattr(message.channel, "name", "unknown")

        embed = discord.Embed(
            title=f"{star_emoji} {count} • #{channel_name}"[:256],
            color=COLOR_DEFAULT,
        )
        embed.set_author(
            name=str(author.display_name)[:256],
            icon_url=author.display_avatar.url,
        )

        content = (message.content or "").strip()
        if content:
            if len(content) > 1000:
                content = content[:1000] + "..."
        else:
            content = "*[No text content]*"

        image_url: Optional[str] = None
        extra_attachments: list = []
        for attachment in message.attachments:
            if attachment.content_type and attachment.content_type.startswith("image/") and image_url is None:
                image_url = attachment.url
            else:
                extra_attachments.append(attachment)
        if image_url is None:
            for e in message.embeds:
                if e.image and e.image.url:
                    image_url = e.image.url
                    break
                if e.thumbnail and e.thumbnail.url:
                    image_url = e.thumbnail.url
                    break

        desc_parts = [content]
        if extra_attachments:
            links = ", ".join(f"[{a.filename}]({a.url})" for a in extra_attachments[:3])
            desc_parts.append(f"**Attachments**: {links}")
        desc_parts.append(f"[Jump to message]({message.jump_url})")
        embed.description = "\n\n".join(desc_parts)

        if image_url:
            embed.set_image(url=image_url)
        embed.set_footer(text=f"User ID: {author.id} • Message ID: {message.id}")
        return embed

    # =========================================================================
    # 3. SLASH COMMANDS
    # =========================================================================

    @app_commands.command(name="config", description="Open the interactive Starboard Control Center")
    @app_commands.default_permissions(manage_guild=True)
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def config(self, interaction: discord.Interaction) -> None:
        """Open the interactive Components V2 Starboard Control Center."""
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            view = create_v2_card_view(
                title="❌ Server Only Command",
                description="This command can only be executed within a Discord server.",
                accent_color=discord.Color.red(),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if not interaction.user.guild_permissions.manage_guild and interaction.user.id != guild.owner_id:
            view = create_v2_card_view(
                title="🔒 Permission Required",
                description="You require the **Manage Server** permission to configure the Starboard.",
                accent_color=discord.Color.red(),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        db = await self._get_db()
        if not db:
            view = create_v2_card_view(
                title="⚠️ Service Unavailable",
                description="Database service is currently unavailable. Please try again later.",
                accent_color=discord.Color.orange(),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        data = await db.get_starboard_config(guild.id)
        dashboard = StarboardDashboardView(self.bot, interaction.user.id, guild, data)
        await interaction.response.send_message(view=dashboard)

    @app_commands.command(name="leaderboard", description="View the most-starred members and messages")
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def leaderboard(self, interaction: discord.Interaction) -> None:
        """Display starboard engagement leaderboard with top members and messages."""
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command must be run inside a server.", ephemeral=True)
            return

        db = await self._get_db()
        if not db:
            await interaction.response.send_message("Database service currently unavailable.", ephemeral=True)
            return

        await interaction.response.defer()

        stats = await db.get_starboard_stats(guild.id)
        top_members = await db.get_starboard_leaderboard(guild.id, limit=10)
        top_messages = await db.get_starboard_top_messages(guild.id, limit=3)

        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        header_text = f"### ⭐ Starboard Leaderboard — {guild.name}\n*The messages your community celebrated most*"
        if guild.icon:
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_text),
                    accessory=discord.ui.Thumbnail(guild.icon.url),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(header_text))
        container.add_item(discord.ui.Separator(visible=True))

        if stats["starred_messages"] == 0:
            container.add_item(
                discord.ui.TextDisplay(
                    "No messages have reached the starboard yet.\n\n"
                    f"{EMOJI_REPLY} React with the star emoji on great messages to see them here!"
                )
            )
            board_view = ModernV2LayoutView()
            board_view.add_item(container)
            await interaction.followup.send(view=board_view)
            return

        stats_text = (
            f"**Server Starboard Stats**\n"
            f"{EMOJI_REPLYCONT} **Starred Messages**: `{stats['starred_messages']:,}`\n"
            f"{EMOJI_REPLYCONT} **Total Stars Awarded**: `{stats['total_stars']:,}`\n"
            f"{EMOJI_REPLY} **Unique Starred Authors**: `{stats['unique_authors']:,}`"
        )
        container.add_item(discord.ui.TextDisplay(stats_text))
        container.add_item(discord.ui.Separator(visible=True))

        member_lines = []
        for rank, row in enumerate(top_members):
            medal = MEDAL_EMOJIS[rank] if rank < len(MEDAL_EMOJIS) else f"`#{rank + 1}`"
            prefix = EMOJI_REPLY if rank == len(top_members) - 1 else EMOJI_REPLYCONT
            member_lines.append(
                f"{prefix} {medal} <@{row['author_id']}> — **{row['total_stars']:,}** stars "
                f"across `{row['starred_messages']}` message(s)"
            )
        container.add_item(
            discord.ui.TextDisplay("**Top Starred Members**\n" + "\n".join(member_lines))
        )

        if top_messages:
            container.add_item(discord.ui.Separator(visible=True))
            message_lines = []
            for rank, row in enumerate(top_messages):
                medal = MEDAL_EMOJIS[rank] if rank < len(MEDAL_EMOJIS) else f"`#{rank + 1}`"
                jump_url = f"https://discord.com/channels/{guild.id}/{row['channel_id']}/{row['message_id']}"
                message_lines.append(
                    f"{EMOJI_REPLYCONT if rank < len(top_messages) - 1 else EMOJI_REPLY} {medal} "
                    f"<@{row['author_id']}> — **{row['star_count']:,}** stars — [View message]({jump_url})"
                )
            container.add_item(
                discord.ui.TextDisplay("**Top Starred Messages**\n" + "\n".join(message_lines))
            )

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Configure with /starboard config • Updated in real time"))

        board_view = ModernV2LayoutView()
        board_view.add_item(container)
        await interaction.followup.send(view=board_view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Starboard(bot))
