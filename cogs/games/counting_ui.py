import asyncio
import logging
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

logger = logging.getLogger("dexel.counting_ui")


class CountingSetCountModal(discord.ui.Modal, title="Set Current Count"):
    def __init__(self, parent_view: "CountingDashboardView", current_val: int):
        super().__init__()
        self.parent_view = parent_view
        self.input_field = discord.ui.TextInput(
            label="Current Count (0 to 1,000,000,000)",
            placeholder="e.g. 42 (the next expected number will be 43)",
            default=str(current_val),
            min_length=1,
            max_length=10,
            required=True,
        )
        self.add_item(self.input_field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.input_field.value.strip()
        try:
            new_val = int(raw)
            if new_val < 0 or new_val > 1_000_000_000:
                raise ValueError()
        except ValueError:
            err_view = create_v2_card_view(
                title="❌ Invalid Count",
                description="Please enter a non-negative whole number between **0** and **1,000,000,000**.",
                accent_color=discord.Color.red(),
            )
            await interaction.response.send_message(view=err_view, ephemeral=True)
            return

        db = await self.parent_view.get_db()
        if db:
            await db.set_count_manually(self.parent_view.guild.id, new_val)
        self.parent_view.invalidate_cog_cache()
        await self.parent_view.update_view(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in CountingSetCountModal: {error}", exc_info=error)
        try:
            err_view = create_v2_card_view(
                title="Configuration Error",
                description="An error occurred while setting the count. Please try again.",
                accent_color=COLOR_DEFAULT,
            )
            if not interaction.response.is_done():
                await interaction.response.send_message(view=err_view, ephemeral=True)
            else:
                await interaction.followup.send(view=err_view, ephemeral=True)
        except Exception:
            pass


class CountingDashboardView(ModernV2LayoutView):
    """Interactive Components V2 Control Center for the Counting Minigame."""

    def __init__(
        self,
        bot: commands.Bot,
        author_id: int,
        guild: discord.Guild,
        data: Dict[str, Any],
    ) -> None:
        super().__init__(timeout=600.0)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.data = data
        self._is_updating = False
        self.build_components()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            view = create_v2_card_view(
                title="🔒 Locked Control Panel",
                description="This control center was opened by another administrator. Run `/counting setup` to open your own session.",
                accent_color=discord.Color.red(),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "supabase_db", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.supabase_db)
        return db

    def invalidate_cog_cache(self) -> None:
        cog = self.bot.get_cog("counting") or self.bot.get_cog("Counting")
        if cog and hasattr(cog, "invalidate_config_cache"):
            cog.invalidate_config_cache(self.guild.id)

    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Header Section
        header_text = (
            "### 🎮 Counting Game Control Center\n"
            "Configure your server's cooperative mathematical counting channel. "
            "Members count sequentially using numbers or math expressions (`+`, `-`, `*`, `/`)."
        )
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

        # Overview Data
        channel_id = self.data.get("channel_id")
        current_count = self.data.get("current_count") or 0
        high_score = self.data.get("high_score") or 0
        last_user_id = self.data.get("last_user_id")

        if channel_id:
            channel_str = f"<#{channel_id}>"
            status_str = "`🟢 Active`"
        else:
            channel_str = "*Not set — counting inactive*"
            status_str = "`🔴 Inactive (No Channel Set)`"

        last_user_str = f"<@{last_user_id}>" if last_user_id else "*None*"
        next_num = current_count + 1

        summary = (
            f"**Current Configuration & Statistics**\n"
            f"{EMOJI_REPLYCONT} **Status**: {status_str}\n"
            f"{EMOJI_REPLYCONT} **Designated Channel**: {channel_str}\n"
            f"{EMOJI_REPLYCONT} **Current Streak**: **{current_count}**\n"
            f"{EMOJI_REPLYCONT} **Next Expected Number**: **{next_num}**\n"
            f"{EMOJI_REPLYCONT} **All-Time High Score**: **{high_score}**\n"
            f"{EMOJI_REPLY} **Last Counter**: {last_user_str}"
        )
        container.add_item(discord.ui.TextDisplay(summary))
        container.add_item(discord.ui.Separator(visible=True))

        # Row 0: Channel Selector
        row_channel = discord.ui.ActionRow()
        channel_select = discord.ui.ChannelSelect(
            placeholder="Select Designated Counting Channel...",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
        )
        channel_select.callback = self._on_channel_selected
        row_channel.add_item(channel_select)
        container.add_item(row_channel)

        # Row 1: Streak Actions
        row_actions = discord.ui.ActionRow()

        btn_set_count = discord.ui.Button(
            label="Set Count",
            style=discord.ButtonStyle.primary,
            emoji="🔢",
        )
        btn_set_count.callback = self._on_set_count_clicked
        row_actions.add_item(btn_set_count)

        btn_reset = discord.ui.Button(
            label="Reset to 0",
            style=discord.ButtonStyle.danger,
            emoji="🔄",
        )
        btn_reset.callback = self._on_reset_clicked
        row_actions.add_item(btn_reset)

        btn_disable = discord.ui.Button(
            label="Unlink Channel",
            style=discord.ButtonStyle.secondary,
            emoji="🚫",
            disabled=(channel_id is None),
        )
        btn_disable.callback = self._on_disable_clicked
        row_actions.add_item(btn_disable)

        btn_refresh = discord.ui.Button(
            label="Refresh",
            style=discord.ButtonStyle.secondary,
            emoji="🔁",
        )
        btn_refresh.callback = self._on_refresh_clicked
        row_actions.add_item(btn_refresh)

        container.add_item(row_actions)

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(
            discord.ui.TextDisplay("-# Select a channel above to link or switch counting. Streak progress is preserved.")
        )

        self.add_item(container)

    # --- Callbacks ---

    async def _on_channel_selected(self, interaction: discord.Interaction) -> None:
        if self._is_updating:
            await interaction.response.defer()
            return
        self._is_updating = True
        try:
            values = interaction.data.get("values", [])
            new_channel_id = int(values[0]) if values else None

            if new_channel_id:
                ch = self.guild.get_channel(new_channel_id)
                if ch:
                    perms = ch.permissions_for(self.guild.me)
                    missing = []
                    if not perms.send_messages:
                        missing.append("Send Messages")
                    if not perms.add_reactions:
                        missing.append("Add Reactions")
                    if not perms.view_channel:
                        missing.append("View Channel")
                    if missing:
                        warn_view = create_v2_card_view(
                            title="⚠️ Missing Channel Permissions",
                            description=f"Dexel is missing permissions in {ch.mention}:\n" + "\n".join(f"- **{m}**" for m in missing),
                            accent_color=discord.Color.orange(),
                        )
                        await interaction.response.send_message(view=warn_view, ephemeral=True)
                        return

            db = await self.get_db()
            if db:
                if new_channel_id:
                    await db.set_counting_channel(self.guild.id, new_channel_id)
                else:
                    await db.disable_counting_channel(self.guild.id)
            self.invalidate_cog_cache()
            await self.update_view(interaction)
        finally:
            self._is_updating = False

    async def _on_set_count_clicked(self, interaction: discord.Interaction) -> None:
        current_val = self.data.get("current_count") or 0
        modal = CountingSetCountModal(self, current_val)
        await interaction.response.send_modal(modal)

    async def _on_reset_clicked(self, interaction: discord.Interaction) -> None:
        if self._is_updating:
            await interaction.response.defer()
            return
        self._is_updating = True
        try:
            db = await self.get_db()
            if db:
                await db.reset_count(self.guild.id)
            self.invalidate_cog_cache()
            await self.update_view(interaction)
        finally:
            self._is_updating = False

    async def _on_disable_clicked(self, interaction: discord.Interaction) -> None:
        if self._is_updating:
            await interaction.response.defer()
            return
        self._is_updating = True
        try:
            db = await self.get_db()
            if db:
                await db.disable_counting_channel(self.guild.id)
            self.invalidate_cog_cache()
            await self.update_view(interaction)
        finally:
            self._is_updating = False

    async def _on_refresh_clicked(self, interaction: discord.Interaction) -> None:
        if self._is_updating:
            await interaction.response.defer()
            return
        self._is_updating = True
        try:
            await self.update_view(interaction)
        finally:
            self._is_updating = False

    async def update_view(self, interaction: discord.Interaction) -> None:
        db = await self.get_db()
        if db:
            self.data = await db.get_counting_config(self.guild.id)
        self.build_components()
        if not interaction.response.is_done():
            await interaction.response.edit_message(view=self)
        else:
            await interaction.edit_original_response(view=self)


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
