from __future__ import annotations

from datetime import datetime
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils.rate_limiter import command_cooldown
from utils.time_parser import get_user_zone, validate_timezone
from utils.ui import (
    COLOR_DEFAULT,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    ModernV2LayoutView,
)


class SetTimezoneModal(discord.ui.Modal, title="Configure Personal Timezone"):
    tz_input = discord.ui.TextInput(
        label="IANA Timezone",
        placeholder="e.g. America/New_York, Asia/Kolkata, UTC, Europe/London",
        max_length=50,
        required=True,
    )

    def __init__(self, settings_view: SettingsView) -> None:
        super().__init__()
        self.settings_view = settings_view
        self.tz_input.default = settings_view.timezone

    async def on_submit(self, interaction: discord.Interaction) -> None:
        clean_tz = self.tz_input.value.strip()
        if not validate_timezone(clean_tz):
            await interaction.response.send_message(
                f"❌ **Invalid Timezone:** `{clean_tz}` is not a recognized IANA timezone.\n"
                "Examples: `America/New_York`, `Asia/Kolkata`, `UTC`, `Europe/London`, `Asia/Tokyo`.",
                ephemeral=True,
            )
            return

        if hasattr(self.settings_view.bot, "get_db"):
            db = self.settings_view.bot.get_db()
        else:
            db = getattr(self.settings_view.bot, "db_manager", None)
            if not db and getattr(self.settings_view.bot, "db_pool", None):
                from utils.db import DatabaseManager
                db = DatabaseManager(self.settings_view.bot.db_pool)

        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        await db.set_user_timezone(interaction.user.id, clean_tz)
        self.settings_view.timezone = clean_tz
        self.settings_view._build_layout()

        try:
            if hasattr(self.settings_view, "message") and self.settings_view.message:
                await self.settings_view.message.edit(view=self.settings_view)
            elif interaction.message:
                await interaction.message.edit(view=self.settings_view)
        except Exception:
            pass

        user_tz = get_user_zone(clean_tz)
        local_now = datetime.now(user_tz)
        await interaction.response.send_message(
            f"✅ **Timezone updated to `{clean_tz}`** (Current local time: `{local_now.strftime('%Y-%m-%d %H:%M:%S')}`).",
            ephemeral=True,
        )


class SettingsView(ModernV2LayoutView):
    def __init__(
        self,
        bot: commands.Bot,
        user_id: int,
        activity_status: bool,
        timezone: str = "UTC",
    ):
        super().__init__(timeout=600.0)
        self.bot = bot
        self.user_id = user_id
        self.activity_status = activity_status
        self.timezone = timezone
        self.message: Optional[discord.InteractionMessage | discord.Message] = None
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        user_tz = get_user_zone(self.timezone)
        local_now = datetime.now(user_tz)
        local_time_str = local_now.strftime("%I:%M %p (%Z)")

        container.add_item(discord.ui.TextDisplay("## User Preferences & Settings"))
        body = (
            "Customize your personal bot notification preferences and timezone below.\n\n"
            f"{EMOJI_REPLYCONT} **Configured Timezone**: `{self.timezone}` • Local Time: `{local_time_str}`\n"
            "  *(Used for natural language reminder scheduling in `/remind`)*\n\n"
            f"{EMOJI_REPLY} **Activity DM Notifications**: `{'ENABLED' if self.activity_status else 'DISABLED'}`\n"
            "  *(Direct message alerts when reaching new activity role tiers)*"
        )
        container.add_item(discord.ui.TextDisplay(body))
        container.add_item(discord.ui.Separator(visible=True))

        # Controls Row
        row = discord.ui.ActionRow()

        act_btn = discord.ui.Button(
            label=f"Activity DMs: {'ON' if self.activity_status else 'OFF'}",
            style=discord.ButtonStyle.success if self.activity_status else discord.ButtonStyle.secondary,
        )
        act_btn.callback = self._on_toggle_activity
        row.add_item(act_btn)

        tz_btn = discord.ui.Button(
            label="Set Timezone",
            emoji="🌐",
            style=discord.ButtonStyle.primary,
            custom_id="settings_btn_tz",
        )
        tz_btn.callback = self._on_set_timezone_click
        row.add_item(tz_btn)

        container.add_item(row)
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay(
            "**Your data**\n"
            f"{EMOJI_REPLY} Download everything Dexel stores about you, or delete it (memory, settings, keys, "
            "reminders, AFK, activity, playlists). Server records like moderation logs and tickets stay with the server."
        ))
        data_row = discord.ui.ActionRow()
        export_btn = discord.ui.Button(label="Download my data", emoji="📦", style=discord.ButtonStyle.secondary)
        export_btn.callback = self._on_export
        data_row.add_item(export_btn)
        purge_btn = discord.ui.Button(label="Delete my data", emoji="🗑️", style=discord.ButtonStyle.danger)
        purge_btn.callback = self._on_purge
        data_row.add_item(purge_btn)
        container.add_item(data_row)

        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the command caller can use these settings buttons.", ephemeral=True)
            return False
        return True

    async def _on_toggle_activity(self, interaction: discord.Interaction) -> None:
        if hasattr(self.bot, "get_db"):
            db = self.bot.get_db()
        else:
            db = getattr(self.bot, "db_manager", None)
            if not db and getattr(self.bot, "db_pool", None):
                from utils.db import DatabaseManager
                db = DatabaseManager(self.bot.db_pool)

        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        self.activity_status = not self.activity_status
        await db.set_user_notification_setting(self.user_id, self.activity_status)
        self._build_layout()
        await interaction.response.edit_message(view=self)

    def _db(self):
        return self.bot.get_db() if hasattr(self.bot, "get_db") else getattr(self.bot, "db_manager", None)

    async def _on_export(self, interaction: discord.Interaction) -> None:
        import io
        import json

        db = self._db()
        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = await db.export_user_data(self.user_id)
        payload = json.dumps(data, indent=2, default=str).encode("utf-8")
        await interaction.followup.send(
            "Here is everything Dexel stores about you.",
            file=discord.File(io.BytesIO(payload), filename=f"dexel-data-{self.user_id}.json"),
            ephemeral=True,
        )

    async def _on_purge(self, interaction: discord.Interaction) -> None:
        from utils.ui import confirm_in_place

        db = self._db()
        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return
        ok = await confirm_in_place(
            interaction,
            "This deletes your memory, settings, own API keys, reminders, AFK status, activity points and playlists "
            "in every server. It can't be undone.",
            confirm_label="Delete my data",
            title="Delete your data?",
        )
        if ok:
            deleted = await db.purge_user_data(self.user_id)
            self.activity_status, self.timezone = True, "UTC"
            text = f"Deleted {sum(deleted.values())} records about you."
        else:
            text = "Nothing was deleted."
        self._build_layout()
        await interaction.edit_original_response(view=self)
        await interaction.followup.send(text, ephemeral=True)

    async def _on_set_timezone_click(self, interaction: discord.Interaction) -> None:
        modal = SetTimezoneModal(self)
        await interaction.response.send_modal(modal)


class Settings(commands.Cog):
    """User preferences and notification settings cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="settings", description="Manage your personal preferences, notifications, and alert settings")
    @command_cooldown(1, 3.0)
    async def settings(self, interaction: discord.Interaction) -> None:
        if hasattr(self.bot, "get_db"):
            db = self.bot.get_db()
        else:
            db = getattr(self.bot, "db_manager", None)
            if not db and getattr(self.bot, "db_pool", None):
                from utils.db import DatabaseManager
                db = DatabaseManager(self.bot.db_pool)

        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        settings_dict = await db.get_user_notification_settings(interaction.user.id)
        activity_status = settings_dict.get("activity_notifications", True)
        user_tz = await db.get_user_timezone(interaction.user.id)

        view = SettingsView(
            bot=self.bot,
            user_id=interaction.user.id,
            activity_status=activity_status,
            timezone=user_tz or "UTC",
        )
        from utils.decorators import should_be_ephemeral
        await interaction.response.send_message(view=view, ephemeral=should_be_ephemeral(interaction, default=False))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Settings(bot))



