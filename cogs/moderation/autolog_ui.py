import asyncio
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List
import discord
from discord import app_commands
from discord.ext import commands
from utils.decorators import require_bot_in_guild
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_view,
    create_v2_card_container,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)


# --- AutoLog Interactive Control Panel View ---
class AutoLogDashboardView(ModernV2LayoutView):
    """Unified interactive Components V2 control panel view for AutoLog channel settings, categories, and toggles."""

    def __init__(
        self,
        bot: commands.Bot,
        author_id: int,
        guild: discord.Guild,
        data: Dict[str, Any],
        current_page: str = "main",
        timeout: float = 300.0,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.data = data
        self.current_page = current_page
        self.build_components()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the administrator who invoked `/autolog` can interact with this control panel.",
                ephemeral=True,
            )
            return False
        return True

    async def get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    async def refresh_data(self) -> None:
        db = await self.get_db()
        if db:
            self.data = await db.get_autolog_config(self.guild.id)

    # --- UI Component Builder ---
    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Header Section
        header_title = f"### 📜 AutoLog Control Panel — {self.guild.name}"
        if self.guild.icon:
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_title),
                    accessory=discord.ui.Thumbnail(self.guild.icon.url),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(header_title))

        container.add_item(discord.ui.Separator(visible=True))

        # Page-specific info text
        channel_id = self.data.get("channel_id")
        channel_str = f"<#{channel_id}>" if channel_id else "*Not Configured*"
        master_enabled = self.data.get("enabled", True)
        status_badge = "`ENABLED`" if (master_enabled and channel_id) else ("`ENABLED (No Channel)`" if master_enabled else "`DISABLED`")

        toggle_keys = [
            "log_bans", "log_kicks", "log_timeouts", "log_unbans", "log_slowmode",
            "log_member_joins", "log_member_leaves", "log_member_role_changes", "log_member_nick_changes",
            "log_message_deletes", "log_message_edits", "log_bulk_deletes",
            "log_channel_updates", "log_role_updates", "log_server_updates", "log_invite_events",
            "log_voice_events", "log_automod",
        ]
        active_count = sum(1 for k in toggle_keys if self.data.get(k, True))
        total_count = len(toggle_keys)

        if self.current_page == "main":
            overview_text = (
                f"Dexel captures server events, moderation actions, and member changes into a single master log channel.\n\n"
                f"{EMOJI_REPLYCONT} **Status**: {status_badge}\n"
                f"{EMOJI_REPLYCONT} **Master Log Channel**: {channel_str}\n"
                f"{EMOJI_REPLY} **Active Event Detectors**: `{active_count}` of `{total_count}` enabled"
            )
            container.add_item(discord.ui.TextDisplay(overview_text))
        elif self.current_page == "summary":
            container.add_item(discord.ui.TextDisplay(f"**Aggregated Event Statistics**\nMaster Log: {channel_str} • Status: {status_badge}"))
        else:
            category_names = {
                "moderation": ("Moderation Actions", "bans, kicks, timeouts, unbans, and slowmode"),
                "members": ("Member Events", "member joins, leaves, role updates, and nicknames"),
                "messages": ("Message Events", "message deletions, message edits, and bulk purges"),
                "server": ("Server & Channel Events", "channels, roles, server settings, and invite events"),
                "voice": ("Voice & AutoMod Events", "voice channel changes and Discord AutoMod triggers"),
            }
            cat_title, cat_desc = category_names.get(self.current_page, ("Event Category", "events"))
            container.add_item(discord.ui.TextDisplay(f"**{cat_title}**\nConfigure logging for {cat_desc} (Target: {channel_str})."))

        container.add_item(discord.ui.Separator(visible=True))

        # Row 0: Category Navigation Dropdown
        nav_row = discord.ui.ActionRow()
        nav_select = discord.ui.Select(
            placeholder="Select Event Category / View Summary...",
            options=[
                discord.SelectOption(
                    label="Main Overview & Master Channel",
                    value="main",
                    description="Configure master log channel & master toggle",
                    default=(self.current_page == "main"),
                ),
                discord.SelectOption(
                    label="Moderation Actions",
                    value="moderation",
                    description="Bans, Kicks, Timeouts, Unbans, Slowmode",
                    default=(self.current_page == "moderation"),
                ),
                discord.SelectOption(
                    label="Member Events",
                    value="members",
                    description="Joins, Leaves, Role Changes, Nicknames",
                    default=(self.current_page == "members"),
                ),
                discord.SelectOption(
                    label="Message Events",
                    value="messages",
                    description="Deletes, Edits, Bulk Message Purges",
                    default=(self.current_page == "messages"),
                ),
                discord.SelectOption(
                    label="Server & Channel Events",
                    value="server",
                    description="Channel Updates, Role Updates, Invites",
                    default=(self.current_page == "server"),
                ),
                discord.SelectOption(
                    label="Voice & AutoMod Events",
                    value="voice",
                    description="Voice Joins/Leaves/Moves, Discord AutoMod",
                    default=(self.current_page == "voice"),
                ),
                discord.SelectOption(
                    label="Weekly & Daily Summary",
                    value="summary",
                    description="View aggregated event count statistics",
                    default=(self.current_page == "summary"),
                ),
            ],
        )
        nav_select.callback = self._on_nav_select
        nav_row.add_item(nav_select)
        container.add_item(nav_row)

        # Page-specific control rows
        if self.current_page == "main":
            self._build_main_controls(container)
        elif self.current_page == "moderation":
            self._build_category_controls(
                container,
                toggles=[
                    ("log_bans", "Bans & Tempbans"),
                    ("log_kicks", "Kicks"),
                    ("log_timeouts", "Timeouts"),
                    ("log_unbans", "Unbans"),
                    ("log_slowmode", "Slowmode"),
                ],
            )
        elif self.current_page == "members":
            self._build_category_controls(
                container,
                toggles=[
                    ("log_member_joins", "Member Joins"),
                    ("log_member_leaves", "Member Leaves"),
                    ("log_member_role_changes", "Role Add/Remove"),
                    ("log_member_nick_changes", "Nicknames"),
                ],
            )
        elif self.current_page == "messages":
            self._build_category_controls(
                container,
                toggles=[
                    ("log_message_deletes", "Message Deletes"),
                    ("log_message_edits", "Message Edits"),
                    ("log_bulk_deletes", "Bulk Purges"),
                ],
            )
        elif self.current_page == "server":
            self._build_category_controls(
                container,
                toggles=[
                    ("log_channel_updates", "Channel Updates"),
                    ("log_role_updates", "Role Updates"),
                    ("log_server_updates", "Server Settings"),
                    ("log_invite_events", "Invite Tracking"),
                ],
            )
        elif self.current_page == "voice":
            self._build_category_controls(
                container,
                toggles=[
                    ("log_voice_events", "Voice Activity"),
                    ("log_automod", "Discord AutoMod"),
                ],
            )
        elif self.current_page == "summary":
            self._build_summary_controls(container)

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Changes take effect immediately in real-time"))
        self.add_item(container)

    def _build_main_controls(self, container: discord.ui.Container) -> None:
        # Channel select
        ch_row = discord.ui.ActionRow()
        channel_select = discord.ui.ChannelSelect(
            placeholder="Select Master AutoLog Text Channel...",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
        )
        channel_select.callback = self._on_channel_select
        ch_row.add_item(channel_select)
        container.add_item(ch_row)

        # Buttons row
        btn_row = discord.ui.ActionRow()
        master_enabled = self.data.get("enabled", True)
        btn_master = discord.ui.Button(
            label=f"Master AutoLog: {'ON' if master_enabled else 'OFF'}",
            style=discord.ButtonStyle.success if master_enabled else discord.ButtonStyle.danger,
        )
        btn_master.callback = self._on_toggle_master
        btn_row.add_item(btn_master)

        toggle_keys = [
            "log_bans", "log_kicks", "log_timeouts", "log_unbans", "log_slowmode",
            "log_member_joins", "log_member_leaves", "log_member_role_changes", "log_member_nick_changes",
            "log_message_deletes", "log_message_edits", "log_bulk_deletes",
            "log_channel_updates", "log_role_updates", "log_server_updates", "log_invite_events",
            "log_voice_events", "log_automod",
        ]
        all_events_on = all(self.data.get(k, True) for k in toggle_keys)
        btn_all_events = discord.ui.Button(
            label=f"Detectors: {'ALL ON' if all_events_on else 'TOGGLE ALL'}",
            style=discord.ButtonStyle.primary if all_events_on else discord.ButtonStyle.secondary,
        )
        btn_all_events.callback = self._on_toggle_all_events
        btn_row.add_item(btn_all_events)
        container.add_item(btn_row)

    def _build_category_controls(self, container: discord.ui.Container, toggles: List[tuple[str, str]]) -> None:
        row1 = discord.ui.ActionRow()
        row2 = discord.ui.ActionRow()

        for idx, (key, label) in enumerate(toggles):
            is_active = self.data.get(key, True)
            btn = discord.ui.Button(
                label=f"{label}: {'ON' if is_active else 'OFF'}",
                style=discord.ButtonStyle.success if is_active else discord.ButtonStyle.secondary,
            )
            btn.callback = self._make_toggle_callback(key)
            if idx < 3:
                row1.add_item(btn)
            else:
                row2.add_item(btn)

        container.add_item(row1)
        if len(row2.children) > 0:
            container.add_item(row2)

        # Batch toggle & Back row
        row_action = discord.ui.ActionRow()
        category_all_on = all(self.data.get(key, True) for key, _ in toggles)
        btn_page_toggle = discord.ui.Button(
            label=f"Category: {'ALL ON' if category_all_on else 'TOGGLE ALL ON'}",
            style=discord.ButtonStyle.primary if category_all_on else discord.ButtonStyle.secondary,
        )
        btn_page_toggle.callback = self._make_batch_page_toggle_callback(toggles, category_all_on)
        row_action.add_item(btn_page_toggle)

        btn_back = discord.ui.Button(label="Back to Overview", style=discord.ButtonStyle.secondary, emoji="↩️")
        btn_back.callback = self._on_back_to_main
        row_action.add_item(btn_back)
        container.add_item(row_action)

    def _build_summary_controls(self, container: discord.ui.Container) -> None:
        row = discord.ui.ActionRow()
        btn_refresh = discord.ui.Button(label="Refresh Statistics", style=discord.ButtonStyle.primary, emoji="🔄")
        btn_refresh.callback = self._on_refresh_summary
        row.add_item(btn_refresh)

        btn_back = discord.ui.Button(label="Back to Overview", style=discord.ButtonStyle.secondary, emoji="↩️")
        btn_back.callback = self._on_back_to_main
        row.add_item(btn_back)
        container.add_item(row)

    # --- Callbacks ---
    async def _on_nav_select(self, interaction: discord.Interaction) -> None:
        self.current_page = interaction.data.get("values", ["main"])[0]
        self.build_components()
        await interaction.response.edit_message(view=self)

    async def _on_back_to_main(self, interaction: discord.Interaction) -> None:
        self.current_page = "main"
        self.build_components()
        await interaction.response.edit_message(view=self)

    async def _on_channel_select(self, interaction: discord.Interaction) -> None:
        values = interaction.data.get("values", [])
        ch_id = int(values[0]) if values else None
        db = await self.get_db()
        if db:
            await db.set_autolog_channel(self.guild.id, ch_id)
            await self.refresh_data()

        self.build_components()
        await interaction.response.edit_message(view=self)

    async def _on_toggle_master(self, interaction: discord.Interaction) -> None:
        new_state = not self.data.get("enabled", True)
        db = await self.get_db()
        if db:
            await db.update_autolog_config(self.guild.id, enabled=new_state)
            await self.refresh_data()
        self.build_components()
        await interaction.response.edit_message(view=self)

    async def _on_toggle_all_events(self, interaction: discord.Interaction) -> None:
        toggle_keys = [
            "log_bans", "log_kicks", "log_timeouts", "log_unbans", "log_slowmode",
            "log_member_joins", "log_member_leaves", "log_member_role_changes", "log_member_nick_changes",
            "log_message_deletes", "log_message_edits", "log_bulk_deletes",
            "log_channel_updates", "log_role_updates", "log_server_updates", "log_invite_events",
            "log_voice_events", "log_automod",
        ]
        all_events_on = all(self.data.get(k, True) for k in toggle_keys)
        new_state = not all_events_on
        updates = {k: new_state for k in toggle_keys}
        if new_state:
            updates["enabled"] = True

        db = await self.get_db()
        if db:
            await db.update_autolog_config(self.guild.id, **updates)
            await self.refresh_data()

        self.build_components()
        await interaction.response.edit_message(view=self)

    def _make_toggle_callback(self, key: str):
        async def callback(interaction: discord.Interaction) -> None:
            new_val = not self.data.get(key, True)
            db = await self.get_db()
            if db:
                await db.update_autolog_config(self.guild.id, **{key: new_val})
                await self.refresh_data()
            self.build_components()
            await interaction.response.edit_message(view=self)
        return callback

    def _make_batch_page_toggle_callback(self, toggles: List[tuple[str, str]], currently_all_on: bool):
        async def callback(interaction: discord.Interaction) -> None:
            new_state = not currently_all_on
            updates = {key: new_state for key, _ in toggles}
            db = await self.get_db()
            if db:
                await db.update_autolog_config(self.guild.id, **updates)
                await self.refresh_data()
            self.build_components()
            await interaction.response.edit_message(view=self)
        return callback

    async def _on_refresh_summary(self, interaction: discord.Interaction) -> None:
        self.build_components()
        await interaction.response.edit_message(view=self)

    async def get_embed(self) -> None:
        """Legacy compatibility hook."""
        return None


# --- Single /autolog Slash Command Cog ---
class AutoLog(commands.Cog):
    """Optionable master AutoLog channel configuration and dashboard."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    @app_commands.command(name="autolog", description="Configure and manage the master server event and moderation AutoLog channel")
    @app_commands.checks.has_permissions(manage_guild=True)
    @require_bot_in_guild()
    async def autolog(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer()

        db = await self._get_db()
        if not db:
            await interaction.followup.send("Database service unavailable.")
            return

        config = await db.get_autolog_config(interaction.guild.id)
        dashboard = AutoLogDashboardView(self.bot, interaction.user.id, interaction.guild, config)
        await interaction.followup.send(view=dashboard)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AutoLog(bot))

