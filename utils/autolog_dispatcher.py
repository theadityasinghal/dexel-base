import asyncio
from datetime import datetime, timezone
import logging
import time
from typing import Optional, Any, Dict, Set, Union
import discord
from discord.ext import commands

from utils.ui import COLOR_DEFAULT, ModernV2LayoutView, create_v2_card_view, create_v2_card_container

logger = logging.getLogger("dexel.autolog")


# In-memory deduplication tracker with timestamp TTL (e.g. 15 seconds)
class ActionDeduplicator:
    def __init__(self, ttl_seconds: float = 15.0):
        self.ttl = ttl_seconds
        self._cache: Dict[str, float] = {}

    def _cleanup(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._cache.items() if now - v > self.ttl]
        for k in expired:
            self._cache.pop(k, None)

    def mark_action(self, guild_id: int, target_id: int, action: str) -> None:
        self._cleanup()
        key = f"{guild_id}:{target_id}:{action.lower()}"
        self._cache[key] = time.monotonic()

    def is_deduplicated(self, guild_id: int, target_id: int, action: str) -> bool:
        self._cleanup()
        key = f"{guild_id}:{target_id}:{action.lower()}"
        return key in self._cache


deduplicator = ActionDeduplicator()


# --- Interactive Mod Action Buttons for Log Views ---
class ModActionLogView(ModernV2LayoutView):
    """Interactive Components V2 view attached to AutoLog moderation cards (e.g. Bans, Timeouts, Kicks)."""

    def __init__(
        self,
        bot: commands.Bot,
        guild_id: int,
        target_id: int,
        action_type: str,
        card_container: Optional[Any] = None,
        timeout: Optional[float] = None,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.guild_id = guild_id
        self.target_id = target_id
        self.action_type = action_type.upper()
        self.disabled_state: Optional[str] = None
        self.card_container = card_container
        self._setup_buttons()

    def set_card_container(self, container: Any) -> None:
        self.card_container = container
        self._setup_buttons()

    def _setup_buttons(self) -> None:
        self.clear_items()
        if self.card_container:
            self.add_item(self.card_container)

        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        row = discord.ui.ActionRow()

        if self.action_type in ("BAN", "TEMPBAN"):
            unban_btn = discord.ui.Button(
                label=self.disabled_state or "Unban User",
                style=discord.ButtonStyle.secondary if self.disabled_state else discord.ButtonStyle.danger,
                disabled=bool(self.disabled_state),
                emoji="🔓",
            )
            unban_btn.callback = self._on_unban_clicked
            row.add_item(unban_btn)

        elif self.action_type == "TIMEOUT":
            untimeout_btn = discord.ui.Button(
                label=self.disabled_state or "Remove Timeout",
                style=discord.ButtonStyle.secondary if self.disabled_state else discord.ButtonStyle.primary,
                disabled=bool(self.disabled_state),
                emoji="🔊",
            )
            untimeout_btn.callback = self._on_untimeout_clicked
            row.add_item(untimeout_btn)

        history_btn = discord.ui.Button(
            label="Mod History",
            style=discord.ButtonStyle.secondary,
            emoji="📜",
        )
        history_btn.callback = self._on_history_clicked
        row.add_item(history_btn)

        container.add_item(row)
        self.add_item(container)

    async def _on_unban_clicked(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("This action can only be performed in a server.", ephemeral=True)
            return

        if not interaction.user.guild_permissions.ban_members and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You lack `Ban Members` permission to unban this user.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        try:
            user_obj = discord.Object(id=self.target_id)
            await interaction.guild.unban(user_obj, reason=f"Unbanned via AutoLog interactive button by {interaction.user}")
        except discord.NotFound:
            await interaction.followup.send("❌ This user is not currently banned.", ephemeral=True)
            return
        except discord.Forbidden:
            await interaction.followup.send("❌ I do not have permissions to unban users.", ephemeral=True)
            return
        except discord.HTTPException as e:
            await interaction.followup.send(f"❌ Failed to unban user: {e}", ephemeral=True)
            return

        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_mod_log(
                guild_id=self.guild_id,
                target_id=self.target_id,
                moderator_id=interaction.user.id,
                action_type="UNBAN",
                reason=f"Unbanned via AutoLog interactive button by {interaction.user}",
            )
            await db.remove_temp_ban(self.guild_id, self.target_id)

        deduplicator.mark_action(self.guild_id, self.target_id, "UNBAN")

        self.disabled_state = f"Unbanned by {interaction.user.name}"
        self._setup_buttons()

        try:
            if interaction.message:
                await interaction.message.edit(view=self)
        except Exception:
            pass

        await interaction.followup.send(f"✅ Successfully unbanned <@{self.target_id}>.", ephemeral=True)

    async def _on_untimeout_clicked(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("This action can only be performed in a server.", ephemeral=True)
            return

        if not interaction.user.guild_permissions.moderate_members and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You lack `Moderate Members` permission to remove timeouts.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        target_member = interaction.guild.get_member(self.target_id)
        if not target_member:
            try:
                target_member = await interaction.guild.fetch_member(self.target_id)
            except (discord.NotFound, discord.HTTPException):
                await interaction.followup.send("❌ Target member is no longer in this server.", ephemeral=True)
                return

        try:
            await target_member.timeout(None, reason=f"Timeout removed via AutoLog interactive button by {interaction.user}")
        except discord.Forbidden:
            await interaction.followup.send("❌ I do not have permissions to remove timeouts for this user.", ephemeral=True)
            return
        except discord.HTTPException as e:
            await interaction.followup.send(f"❌ Failed to lift timeout: {e}", ephemeral=True)
            return

        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_mod_log(
                guild_id=self.guild_id,
                target_id=self.target_id,
                moderator_id=interaction.user.id,
                action_type="UNTIMEOUT",
                reason=f"Timeout lifted via AutoLog interactive button by {interaction.user}",
            )

        deduplicator.mark_action(self.guild_id, self.target_id, "UNTIMEOUT")

        self.disabled_state = f"Timeout Removed by {interaction.user.name}"
        self._setup_buttons()

        try:
            if interaction.message:
                await interaction.message.edit(view=self)
        except Exception:
            pass

        await interaction.followup.send(f"✅ Successfully removed timeout for {target_member.mention}.", ephemeral=True)

    async def _on_history_clicked(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("This action can only be performed in a server.", ephemeral=True)
            return

        if not interaction.user.guild_permissions.moderate_members and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ You lack `Moderate Members` permission to view moderation history.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        db = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("❌ Database service unavailable.", ephemeral=True)
            return

        logs = await db.get_mod_logs(guild_id=self.guild_id, target_id=self.target_id, limit=10)
        if not logs:
            view = create_v2_card_view(
                title="Moderation History",
                description=f"No moderation history recorded for <@{self.target_id}>.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.followup.send(view=view, ephemeral=True)
            return

        badge_map = {
            "BAN": "🔨 Ban",
            "TEMPBAN": "⏳ Tempban",
            "UNBAN": "🟢 Unban",
            "KICK": "👢 Kick",
            "TIMEOUT": "⏱️ Timeout",
            "UNTIMEOUT": "🔊 Untimeout",
        }

        lines = []
        for entry in logs:
            badge = badge_map.get(entry["action_type"], entry["action_type"])
            created_ts = int(entry["created_at"].timestamp())
            mod_str = f"<@{entry['moderator_id']}>"
            reason_str = entry["reason"] or "No reason provided"
            lines.append(f"**{badge}** by {mod_str} (<t:{created_ts}:R>)\n└ *Reason:* {reason_str}")

        view = create_v2_card_view(
            title=f"Moderation History — User {self.target_id}",
            description="\n\n".join(lines),
            footer=f"Showing recent {len(logs)} records",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view, ephemeral=True)


# --- AutoLog Dispatcher Service ---
class AutoLogDispatcher:
    """Centralized dispatcher to deliver structured Components V2 cards to the single master autolog channel."""

    @staticmethod
    async def dispatch(
        bot: commands.Bot,
        guild: discord.Guild,
        event_category: str,
        event_type: str,
        embed: Optional[Union[discord.Embed, ModernV2LayoutView, Any]] = None,
        view: Optional[discord.ui.View] = None,
    ) -> Optional[discord.Message]:
        """Check configuration, convert card to Components V2 LayoutView, deliver to master channel, and increment stats."""
        db = getattr(bot, "db_manager", None)
        if not db and getattr(bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(bot.db_pool)

        if not db:
            logger.warning(f"[AutoLog] Cannot dispatch '{event_type}' for guild {guild.id if guild else 'Unknown'}: Database manager is not connected.")
            return None

        if not guild:
            logger.debug(f"[AutoLog] Cannot dispatch '{event_type}': Guild object is None.")
            return None

        try:
            config = await db.get_autolog_config(guild.id)
        except Exception as e:
            logger.error(f"[AutoLog] Failed to fetch autolog config for guild {guild.id} ({guild.name}): {e}", exc_info=True)
            return None

        # Check if master logging is enabled
        if not config.get("enabled", True):
            logger.debug(f"[AutoLog] Skipped '{event_type}' for guild {guild.id} ({guild.name}): Master AutoLog is disabled.")
            return None

        # Check toggle for specific event_type
        toggle_key = f"log_{event_type}"
        if toggle_key in config and not config[toggle_key]:
            logger.debug(f"[AutoLog] Skipped '{event_type}' for guild {guild.id} ({guild.name}): Event toggle '{toggle_key}' is OFF.")
            return None

        channel_id = config.get("channel_id")
        if not channel_id:
            logger.debug(f"[AutoLog] Skipped '{event_type}' for guild {guild.id} ({guild.name}): No master AutoLog channel configured.")
            return None

        channel = guild.get_channel(channel_id)
        if not channel:
            try:
                channel = await bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.HTTPException) as e:
                logger.warning(f"[AutoLog] Guild {guild.id} ({guild.name}) configured channel {channel_id} could not be fetched: {e}")
                return None

        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            logger.warning(f"[AutoLog] Configured channel {channel_id} in guild {guild.id} is {type(channel)}, expected TextChannel or Thread.")
            return None

        me = guild.me or (guild.get_member(bot.user.id) if bot.user else None)
        if me:
            perms = channel.permissions_for(me)
            if not perms.send_messages:
                logger.warning(f"[AutoLog] Bot lacks 'Send Messages' permission in guild {guild.id} channel #{channel.name} ({channel_id}).")
                return None
            if not perms.embed_links:
                logger.warning(f"[AutoLog] Bot lacks 'Embed Links' permission in guild {guild.id} channel #{channel.name} ({channel_id}).")
                return None

        # Assemble Components V2 Card
        final_view: Optional[ModernV2LayoutView] = None
        if isinstance(embed, ModernV2LayoutView):
            final_view = embed
        elif isinstance(embed, discord.Embed):
            fields_list = [(f.name, f.value, f.inline) for f in embed.fields]
            thumb = embed.thumbnail.url if embed.thumbnail else (embed.author.icon_url if embed.author else None)
            foot = embed.footer.text if embed.footer else None

            subtitle = f"Actor: **{embed.author.name}**" if (embed.author and embed.author.name) else None

            card_container = create_v2_card_container(
                title=embed.title,
                subtitle=subtitle,
                description=embed.description,
                fields=fields_list,
                footer=foot,
                thumbnail_url=thumb,
                accent_color=embed.color or COLOR_DEFAULT,
                include_divider=True,
            )

            if isinstance(view, ModActionLogView):
                view.set_card_container(card_container)
                final_view = view
            elif isinstance(view, ModernV2LayoutView):
                if card_container:
                    view.children.insert(0, card_container)
                final_view = view
            else:
                final_view = ModernV2LayoutView(timeout=None)
                if card_container:
                    final_view.add_item(card_container)
                if view:
                    for child in view.children:
                        final_view.add_item(child)
        else:
            if isinstance(view, ModernV2LayoutView):
                final_view = view
            else:
                final_view = ModernV2LayoutView(timeout=None)
                if view:
                    for child in view.children:
                        final_view.add_item(child)

        try:
            message = await channel.send(view=final_view)
            logger.info(f"[AutoLog] Successfully logged '{event_category}:{event_type}' in guild {guild.id} (#{channel.name})")
            # Increment aggregated daily stats in background
            asyncio.create_task(db.increment_autolog_count(guild.id, event_category, event_type))
            return message
        except discord.Forbidden as e:
            logger.error(f"[AutoLog] Forbidden when sending Components V2 card to guild {guild.id} channel #{channel.name} ({channel_id}): {e}")
            return None
        except Exception as e:
            logger.error(f"[AutoLog] Error dispatching to guild {guild.id} channel {channel_id}: {e}", exc_info=True)
            return None
