from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands
from utils.ui import (
    EMOJI_REPLY,
    COLOR_DEFAULT,
    ModernV2LayoutView,
)


class SettingsView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, user_id: int, activity_status: bool):
        super().__init__(timeout=120)
        self.bot = bot
        self.user_id = user_id
        self.activity_status = activity_status
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        container.add_item(discord.ui.TextDisplay("## User Preferences & Notifications"))
        container.add_item(
            discord.ui.TextDisplay(
                "Customize your personal bot notification preferences below.\n\n"
                f"{EMOJI_REPLY} **Activity DM Notifications**: `{'ENABLED' if self.activity_status else 'DISABLED'}`\n"
                "*(Direct message alerts when reaching new activity role tiers)*"
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()

        act_btn = discord.ui.Button(
            label=f"Activity DMs: {'ON' if self.activity_status else 'OFF'}",
            style=discord.ButtonStyle.success if self.activity_status else discord.ButtonStyle.secondary,
        )
        act_btn.callback = self._on_toggle_activity
        row.add_item(act_btn)

        container.add_item(row)
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Click the button above to toggle your notification settings."))

        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the command caller can use these settings buttons.", ephemeral=True)
            return False
        return True

    async def _on_toggle_activity(self, interaction: discord.Interaction) -> None:
        if not self.bot.db_manager:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        self.activity_status = not self.activity_status
        await self.bot.db_manager.set_user_notification_setting(self.user_id, self.activity_status)
        self._build_layout()
        await interaction.response.edit_message(view=self)


class Settings(commands.Cog):
    """User preferences and notification settings cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="settings", description="Manage your personal notification preferences")
    async def settings(self, interaction: discord.Interaction) -> None:
        db = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        settings_dict = await db.get_user_notification_settings(interaction.user.id)
        activity_status = settings_dict.get("activity_notifications", True)

        view = SettingsView(
            bot=self.bot,
            user_id=interaction.user.id,
            activity_status=activity_status,
        )
        await interaction.response.send_message(view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Settings(bot))
