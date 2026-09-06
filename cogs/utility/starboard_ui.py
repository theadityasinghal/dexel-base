from typing import Any, Dict, Optional
import discord
from discord.ext import commands

from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_view,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)


# --- Threshold Modal ---
class StarboardThresholdModal(discord.ui.Modal, title="Configure Star Threshold"):
    def __init__(self, parent_view: "StarboardDashboardView", current_val: int):
        super().__init__()
        self.parent_view = parent_view
        self.input_field = discord.ui.TextInput(
            label="Star Threshold (1-25)",
            placeholder="Minimum unique reactions before a message is starred (e.g. 3)",
            default=str(current_val),
            min_length=1,
            max_length=2,
            required=True,
        )
        self.add_item(self.input_field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.input_field.value.strip()
        try:
            new_val = int(raw)
            if not 1 <= new_val <= 25:
                raise ValueError()
        except ValueError:
            err_view = create_v2_card_view(
                title="❌ Invalid Threshold",
                description="Please enter a whole number between **1** and **25**.",
                accent_color=discord.Color.red(),
            )
            await interaction.response.send_message(view=err_view, ephemeral=True)
            return

        self.parent_view.data["threshold"] = new_val
        db = await self.parent_view.get_db()
        if db:
            await db.update_starboard_config(self.parent_view.guild.id, threshold=new_val)
        self.parent_view.invalidate_cog_cache()
        await self.parent_view.update_view(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.starboard").error(f"Error in StarboardThresholdModal: {error}", exc_info=error)
        try:
            err_view = create_v2_card_view(
                title="Configuration Error",
                description="An error occurred while saving the threshold. Please try again.",
                accent_color=COLOR_DEFAULT,
            )
            if not interaction.response.is_done():
                await interaction.response.send_message(view=err_view, ephemeral=True)
            else:
                await interaction.followup.send(view=err_view, ephemeral=True)
        except Exception:
            pass


# --- Star Emoji Modal ---
class StarboardEmojiModal(discord.ui.Modal, title="Configure Star Emoji"):
    def __init__(self, parent_view: "StarboardDashboardView", current_val: str):
        super().__init__()
        self.parent_view = parent_view
        self.input_field = discord.ui.TextInput(
            label="Star Emoji",
            placeholder="A unicode emoji (⭐) or custom emoji like <:name:1234567890>",
            default=current_val,
            min_length=1,
            max_length=64,
            required=True,
        )
        self.add_item(self.input_field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.input_field.value.strip()
        parsed = discord.PartialEmoji.from_str(raw)
        if parsed.is_unicode_emoji():
            new_val = parsed.name
        elif parsed.is_custom_emoji() and parsed.id is not None:
            new_val = str(parsed)
            # Warn if custom emoji is not accessible in this guild
            guild_emoji = discord.utils.get(self.parent_view.guild.emojis, id=parsed.id)
            bot_emoji = self.parent_view.bot.get_emoji(parsed.id)
            if not guild_emoji and not bot_emoji:
                warn_view = create_v2_card_view(
                    title="⚠️ External Custom Emoji",
                    description=(
                        f"The emoji `{new_val}` is from an external server that Dexel does not share. "
                        "Members without Discord Nitro will not be able to use it."
                    ),
                    accent_color=discord.Color.orange(),
                )
                try:
                    await interaction.response.send_message(view=warn_view, ephemeral=True)
                except Exception:
                    pass
        else:
            err_view = create_v2_card_view(
                title="❌ Invalid Emoji",
                description="Please provide a standard unicode emoji or a **custom emoji mention** (`<:name:id>`).",
                accent_color=discord.Color.red(),
            )
            await interaction.response.send_message(view=err_view, ephemeral=True)
            return

        self.parent_view.data["star_emoji"] = new_val
        db = await self.parent_view.get_db()
        if db:
            await db.update_starboard_config(self.parent_view.guild.id, star_emoji=new_val)
        self.parent_view.invalidate_cog_cache()
        await self.parent_view.update_view(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.starboard").error(f"Error in StarboardEmojiModal: {error}", exc_info=error)
        try:
            err_view = create_v2_card_view(
                title="Configuration Error",
                description="An error occurred while saving the emoji. Please try again.",
                accent_color=COLOR_DEFAULT,
            )
            if not interaction.response.is_done():
                await interaction.response.send_message(view=err_view, ephemeral=True)
            else:
                await interaction.followup.send(view=err_view, ephemeral=True)
        except Exception:
            pass


# --- Main Starboard Dashboard View (Components V2 Only) ---
class StarboardDashboardView(ModernV2LayoutView):
    """
    Master Interactive Components V2 Control Center for the Dexel Starboard System.
    Strictly uses Discord Components V2 Containers (NO legacy embeds).
    """

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, data: Dict[str, Any]):
        super().__init__(timeout=900.0)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.data = dict(data)
        self._is_updating = False
        self.build_components()

    async def get_db(self) -> Any:
        if hasattr(self.bot, "get_db"):
            return await self.bot.get_db()
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "supabase_db", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.supabase_db)
        return db

    def invalidate_cog_cache(self) -> None:
        cog = self.bot.get_cog("Starboard")
        if cog:
            cog.invalidate_config_cache(self.guild.id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            msg_container = create_v2_card_view(
                title="🔒 Access Restricted",
                description="Only the administrator who opened this Starboard Control Center can interact with its controls.",
                accent_color=discord.Color.red(),
            )
            await interaction.response.send_message(view=msg_container, ephemeral=True)
            return False
        return True

    async def update_view(self, interaction: discord.Interaction) -> None:
        db = await self.get_db()
        if db:
            self.data = await db.get_starboard_config(self.guild.id)

        self.build_components()
        if interaction.response.is_done():
            if getattr(interaction, "message", None):
                await interaction.message.edit(view=self)
            else:
                await interaction.edit_original_response(view=self)
        else:
            await interaction.response.edit_message(view=self)

    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Header with Guild Icon
        header_text = f"### ⭐ Starboard Control Center — {self.guild.name}\n*Celebrate the best messages your community creates*"
        if self.guild.icon:
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_text),
                    accessory=discord.ui.Thumbnail(self.guild.icon.url),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(header_text))

        container.add_item(discord.ui.Separator(visible=True))

        explanation_text = (
            "**What is a Starboard?**\n"
            "When members react to a message with the star emoji and it crosses your threshold, "
            "Dexel archives it to your starboard channel as a live-updating embed with the author, content, "
            "and a jump link back to the original.\n\n"
            "Starboard entries are **kept and updated** — the embed's star count tracks the original message in real time."
        )
        container.add_item(discord.ui.TextDisplay(explanation_text))
        container.add_item(discord.ui.Separator(visible=True))

        # Configuration Overview
        channel_id = self.data.get("channel_id")
        channel_str = f"<#{channel_id}>" if channel_id else "*Not set — starboard inactive*"
        threshold = self.data.get("threshold", 3)
        star_emoji = self.data.get("star_emoji", "⭐")
        is_enabled = self.data.get("enabled", True)
        enabled_str = "`🟢 Enabled`" if is_enabled else "`🔴 Disabled`"
        allow_self = self.data.get("allow_self_star", True)
        self_str = "`Counts`" if allow_self else "`Ignored`"
        allow_bots = self.data.get("allow_bots", False)
        bots_str = "`Allowed`" if allow_bots else "`Excluded`"

        ignore_channels = self.data.get("ignore_channels", [])
        if ignore_channels:
            ignore_str = ", ".join(f"<#{c}>" for c in ignore_channels)
        else:
            ignore_str = "*None*"

        config_summary = (
            f"**Current Configuration**\n"
            f"{EMOJI_REPLYCONT} **Status**: {enabled_str}\n"
            f"{EMOJI_REPLYCONT} **Starboard Channel**: {channel_str}\n"
            f"{EMOJI_REPLYCONT} **Star Emoji**: {star_emoji}\n"
            f"{EMOJI_REPLYCONT} **Threshold**: `{threshold}` unique reactions\n"
            f"{EMOJI_REPLYCONT} **Author Self-Star**: {self_str}\n"
            f"{EMOJI_REPLYCONT} **Bot Messages**: {bots_str}\n"
            f"{EMOJI_REPLY} **Ignored Channels**: {ignore_str}"
        )
        container.add_item(discord.ui.TextDisplay(config_summary))
        container.add_item(discord.ui.Separator(visible=True))

        # Row 0: Starboard Channel Select
        row_channel = discord.ui.ActionRow()
        channel_select = discord.ui.ChannelSelect(
            placeholder="Select Starboard Text Channel...",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
        )
        channel_select.callback = self._on_channel_selected
        row_channel.add_item(channel_select)
        container.add_item(row_channel)

        # Row 1: Enable/Disable, Threshold, Emoji
        row_core = discord.ui.ActionRow()

        btn_toggle = discord.ui.Button(
            label="Starboard: ON" if is_enabled else "Starboard: OFF",
            style=discord.ButtonStyle.success if is_enabled else discord.ButtonStyle.secondary,
            emoji="⭐",
        )
        btn_toggle.callback = self._toggle_enabled
        row_core.add_item(btn_toggle)

        btn_threshold = discord.ui.Button(label=f"Threshold: {threshold}", style=discord.ButtonStyle.primary, emoji="🔢")
        btn_threshold.callback = self._open_threshold_modal
        row_core.add_item(btn_threshold)

        btn_emoji = discord.ui.Button(label="Change Star Emoji", style=discord.ButtonStyle.secondary, emoji="✏️")
        btn_emoji.callback = self._open_emoji_modal
        row_core.add_item(btn_emoji)

        container.add_item(row_core)

        # Row 2: Self-Star, Bot Messages, Reset
        row_rules = discord.ui.ActionRow()

        btn_self = discord.ui.Button(
            label="Self-Star: COUNTS" if allow_self else "Self-Star: IGNORED",
            style=discord.ButtonStyle.primary if allow_self else discord.ButtonStyle.secondary,
            emoji="🙋",
        )
        btn_self.callback = self._toggle_self_star
        row_rules.add_item(btn_self)

        btn_bots = discord.ui.Button(
            label="Bot Messages: ALLOWED" if allow_bots else "Bot Messages: EXCLUDED",
            style=discord.ButtonStyle.primary if allow_bots else discord.ButtonStyle.secondary,
            emoji="🤖",
        )
        btn_bots.callback = self._toggle_allow_bots
        row_rules.add_item(btn_bots)

        btn_reset = discord.ui.Button(label="Reset Defaults", style=discord.ButtonStyle.secondary, emoji="🔄")
        btn_reset.callback = self._reset_defaults
        row_rules.add_item(btn_reset)

        container.add_item(row_rules)

        # Row 3: Ignored Channels Multi-Select
        row_ignore = discord.ui.ActionRow()
        ignore_select = discord.ui.ChannelSelect(
            placeholder="Select Ignored Channels (Max 10 — never starred)...",
            channel_types=[discord.ChannelType.text, discord.ChannelType.voice, discord.ChannelType.forum],
            min_values=0,
            max_values=10,
        )
        ignore_select.callback = self._on_ignore_channels_selected
        row_ignore.add_item(ignore_select)
        container.add_item(row_ignore)

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Use the selectors above to route the starboard and exclude channels"))
        self.add_item(container)

    # --- Callbacks ---

    async def _on_channel_selected(self, interaction: discord.Interaction) -> None:
        if self._is_updating:
            await interaction.response.defer()
            return
        self._is_updating = True
        try:
            values = interaction.data.get("values", [])
            channel_id = int(values[0]) if values else None
            
            # Check permissions if a channel is selected
            if channel_id:
                ch = self.guild.get_channel(channel_id)
                if ch:
                    perms = ch.permissions_for(self.guild.me)
                    if not (perms.send_messages and perms.embed_links and perms.view_channel):
                        warn_card = create_v2_card_view(
                            title="⚠️ Missing Permissions in Channel",
                            description=(
                                f"Dexel lacks **View Channel**, **Send Messages**, or **Embed Links** permissions in <#{channel_id}>.\n\n"
                                f"Please grant Dexel these permissions so starboard posts can be delivered."
                            ),
                            accent_color=discord.Color.orange(),
                        )
                        try:
                            if not interaction.response.is_done():
                                await interaction.response.send_message(view=warn_card, ephemeral=True)
                            else:
                                await interaction.followup.send(view=warn_card, ephemeral=True)
                        except Exception:
                            pass

            self.data["channel_id"] = channel_id
            db = await self.get_db()
            if db:
                await db.update_starboard_config(self.guild.id, channel_id=channel_id)
            self.invalidate_cog_cache()
            await self.update_view(interaction)
        finally:
            self._is_updating = False

    async def _toggle_enabled(self, interaction: discord.Interaction) -> None:
        if self._is_updating:
            await interaction.response.defer()
            return
        self._is_updating = True
        try:
            new_val = not self.data.get("enabled", True)
            self.data["enabled"] = new_val
            db = await self.get_db()
            if db:
                await db.update_starboard_config(self.guild.id, enabled=new_val)
            self.invalidate_cog_cache()
            await self.update_view(interaction)
        finally:
            self._is_updating = False

    async def _toggle_self_star(self, interaction: discord.Interaction) -> None:
        if self._is_updating:
            await interaction.response.defer()
            return
        self._is_updating = True
        try:
            new_val = not self.data.get("allow_self_star", True)
            self.data["allow_self_star"] = new_val
            db = await self.get_db()
            if db:
                await db.update_starboard_config(self.guild.id, allow_self_star=new_val)
            self.invalidate_cog_cache()
            await self.update_view(interaction)
        finally:
            self._is_updating = False

    async def _toggle_allow_bots(self, interaction: discord.Interaction) -> None:
        if self._is_updating:
            await interaction.response.defer()
            return
        self._is_updating = True
        try:
            new_val = not self.data.get("allow_bots", False)
            self.data["allow_bots"] = new_val
            db = await self.get_db()
            if db:
                await db.update_starboard_config(self.guild.id, allow_bots=new_val)
            self.invalidate_cog_cache()
            await self.update_view(interaction)
        finally:
            self._is_updating = False

    async def _open_threshold_modal(self, interaction: discord.Interaction) -> None:
        modal = StarboardThresholdModal(self, self.data.get("threshold", 3))
        await interaction.response.send_modal(modal)

    async def _open_emoji_modal(self, interaction: discord.Interaction) -> None:
        modal = StarboardEmojiModal(self, self.data.get("star_emoji", "⭐"))
        await interaction.response.send_modal(modal)

    async def _on_ignore_channels_selected(self, interaction: discord.Interaction) -> None:
        if self._is_updating:
            await interaction.response.defer()
            return
        self._is_updating = True
        try:
            values = interaction.data.get("values", [])
            channel_ids = [int(v) for v in values]
            self.data["ignore_channels"] = channel_ids
            db = await self.get_db()
            if db:
                await db.update_starboard_config(self.guild.id, ignore_channels=channel_ids)
            self.invalidate_cog_cache()
            await self.update_view(interaction)
        finally:
            self._is_updating = False

    async def _reset_defaults(self, interaction: discord.Interaction) -> None:
        if self._is_updating:
            await interaction.response.defer()
            return
        self._is_updating = True
        try:
            defaults = {
                "star_emoji": "⭐",
                "threshold": 3,
                "ignore_channels": [],
                "allow_self_star": True,
                "allow_bots": False,
                "enabled": True,
            }
            self.data.update(defaults)
            db = await self.get_db()
            if db:
                await db.update_starboard_config(self.guild.id, **defaults)
            self.invalidate_cog_cache()
            await self.update_view(interaction)
        finally:
            self._is_updating = False


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
