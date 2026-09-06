import asyncio
from typing import Optional, Dict, Any, List
import discord
from discord.ext import commands

from config import config
from utils.image_generator import ImageGenerator
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_card,
    create_v2_card_view,
    create_v2_card_container,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)


# --- Generic Config Text Modal ---
class GreetingsConfigModal(discord.ui.Modal):
    def __init__(self, title: str, label: str, default_val: str, field_key: str, parent_view: Any, placeholder: str = ""):
        super().__init__(title=title[:45])
        self.field_key = field_key
        self.parent_view = parent_view
        self.input_field = discord.ui.TextInput(
            label=label[:45],
            style=discord.TextStyle.paragraph if len(default_val) > 40 or field_key.endswith("_message") else discord.TextStyle.short,
            default=default_val,
            placeholder=placeholder or "Enter value...",
            max_length=1000,
            required=False,
        )
        self.add_item(self.input_field)

    async def on_submit(self, interaction: discord.Interaction):
        val = self.input_field.value.strip()

        # Validate hex color inputs
        if self.field_key.endswith("_accent_color"):
            clean = val.lstrip("#")
            if len(clean) != 6 or not all(c in "0123456789abcdefABCDEF" for c in clean):
                val = "#5865F2" if "join" in self.field_key else "#ED4245"
            else:
                val = f"#{clean.upper()}"

        self.parent_view.data[self.field_key] = val
        
        db = await self.parent_view.get_db()
        if db:
            await db.update_greetings_config(self.parent_view.guild.id, **{self.field_key: val})
            self.parent_view.invalidate_cache()

        await self.parent_view.update_view(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.greetings").error(f"Error in GreetingsConfigModal: {error}", exc_info=error)
        try:
            err_view = create_v2_card_view(
                title="Configuration Error",
                description="An error occurred while saving your greetings configuration. Please try again.",
                accent_color=COLOR_DEFAULT,
            )
            if not interaction.response.is_done():
                await interaction.response.send_message(view=err_view, ephemeral=True)
            else:
                await interaction.followup.send(view=err_view, ephemeral=True)
        except Exception:
            pass


# --- Base Configuration View ---
class BaseGreetingsView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, data: Dict[str, Any]):
        super().__init__(timeout=600.0)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.data = dict(data)

    def invalidate_cache(self) -> None:
        """Invalidate the Greeting cog's in-memory TTL config cache."""
        cog = self.bot.get_cog("Greeting")
        if cog and hasattr(cog, "invalidate_config_cache"):
            cog.invalidate_config_cache(self.guild.id)

    async def get_db(self) -> Any:
        if hasattr(self.bot, "get_db"):
            return await self.bot.get_db()
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "supabase_db", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.supabase_db)
        return db

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the admin configuring greetings can use these controls.", ephemeral=True)
            return False
        return True

    def _hex_to_color(self, hex_str: str, default: discord.Color) -> discord.Color:
        try:
            clean_hex = hex_str.lstrip("#")
            return discord.Color(int(clean_hex, 16))
        except Exception:
            return default

    async def update_view(self, interaction: discord.Interaction):
        db = await self.get_db()
        if db:
            self.data = await db.get_greetings_config(self.guild.id)
        
        self.build_components()

        if interaction.response.is_done():
            if getattr(interaction, "message", None):
                await interaction.message.edit(view=self)
            else:
                await interaction.edit_original_response(view=self)
        else:
            await interaction.response.edit_message(view=self)

    async def on_timeout(self) -> None:
        """Disable buttons/selects when the dashboard view expires."""
        for item in self.children:
            if hasattr(item, "disabled"):
                item.disabled = True
            elif isinstance(item, discord.ui.Container):
                for sub_item in item.children:
                    if hasattr(sub_item, "disabled"):
                        sub_item.disabled = True
                    elif isinstance(sub_item, discord.ui.ActionRow):
                        for comp in sub_item.children:
                            if hasattr(comp, "disabled"):
                                comp.disabled = True

    def build_components(self):
        pass

    async def get_embed(self) -> None:
        """Legacy compatibility hook."""
        return None


# --- 1. Main Overview Control Panel ---
class GreetingMainDashboardView(BaseGreetingsView):
    """Main panel displaying summary of Join and Leave settings in Components V2."""

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, data: Dict[str, Any]):
        super().__init__(bot, author_id, guild, data)
        self.build_components()

    def build_components(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        header_text = f"### 👋 Greetings Control Panel — {self.guild.name}"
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

        join_ch = f"<#{self.data['join_channel_id']}>" if self.data.get('join_channel_id') else "*Disabled*"
        leave_ch = f"<#{self.data['leave_channel_id']}>" if self.data.get('leave_channel_id') else "*Disabled*"

        roles = [f"<@&{r}>" for r in self.data.get('auto_roles', [])]
        roles_str = ", ".join(roles) if roles else "None"

        overview_text = (
            f"**Join (Welcome) Overview**\n"
            f"{EMOJI_REPLYCONT} **Channel**: {join_ch}\n"
            f"{EMOJI_REPLYCONT} **Format**: `{self.data.get('join_format', 'basic').upper()}`\n"
            f"{EMOJI_REPLYCONT} **Accent Color**: `{self.data.get('join_accent_color', '#5865F2')}`\n"
            f"{EMOJI_REPLYCONT} **Ping Placement**: `{self.data.get('join_ping_mode', 'outside').upper()}`\n"
            f"{EMOJI_REPLYCONT} **Auto-Delete**: `{self.data.get('join_auto_delete_sec', 0)}s`\n"
            f"{EMOJI_REPLY} **Auto-Roles**: {roles_str}\n\n"
            f"**Leave (Goodbye) Overview**\n"
            f"{EMOJI_REPLYCONT} **Channel**: {leave_ch}\n"
            f"{EMOJI_REPLYCONT} **Format**: `{self.data.get('leave_format', 'basic').upper()}`\n"
            f"{EMOJI_REPLYCONT} **Accent Color**: `{self.data.get('leave_accent_color', '#ED4245')}`\n"
            f"{EMOJI_REPLY} **Ping Placement**: `{self.data.get('leave_ping_mode', 'none').upper()}`"
        )
        container.add_item(discord.ui.TextDisplay(overview_text))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        btn_join = discord.ui.Button(label="Configure Join Greetings", style=discord.ButtonStyle.primary, emoji="📥")
        btn_join.callback = self._open_join_config
        row.add_item(btn_join)

        btn_leave = discord.ui.Button(label="Configure Leave Greetings", style=discord.ButtonStyle.secondary, emoji="📤")
        btn_leave.callback = self._open_leave_config
        row.add_item(btn_leave)

        container.add_item(row)
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Click 'Configure Join' or 'Configure Leave' to customize templates and test previews"))
        self.add_item(container)

    async def _open_join_config(self, interaction: discord.Interaction):
        join_view = JoinConfigView(self.bot, self.author_id, self.guild, self.data)
        await interaction.response.edit_message(view=join_view)

    async def _open_leave_config(self, interaction: discord.Interaction):
        leave_view = LeaveConfigView(self.bot, self.author_id, self.guild, self.data)
        await interaction.response.edit_message(view=leave_view)


# --- 2. Dedicated Join Configuration Panel ---
class JoinConfigView(BaseGreetingsView):
    """Detailed Components V2 configuration panel for all Join (Welcome) settings."""

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, data: Dict[str, Any]):
        super().__init__(bot, author_id, guild, data)
        self.image_gen = ImageGenerator()
        self.build_components()

    def build_components(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        join_ch = f"<#{self.data['join_channel_id']}>" if self.data.get('join_channel_id') else "*Disabled*"
        join_msg = self.data.get('join_message') or config.DEFAULT_JOIN_MESSAGE

        header_text = (
            f"### 📥 Join (Welcome) Configuration — {self.guild.name}\n"
            f"{EMOJI_REPLYCONT} **Target Channel**: {join_ch}\n"
            f"{EMOJI_REPLYCONT} **Format**: `{self.data.get('join_format', 'basic').upper()}`\n"
            f"{EMOJI_REPLYCONT} **Accent Color**: `{self.data.get('join_accent_color', '#5865F2')}`\n"
            f"{EMOJI_REPLYCONT} **Ping Mode**: `{self.data.get('join_ping_mode', 'outside').upper()}`\n"
            f"{EMOJI_REPLY} **Auto-Delete**: `{self.data.get('join_auto_delete_sec', 0)}s`\n\n"
            f"**Current Message Template**:\n_{join_msg}_"
        )
        container.add_item(discord.ui.TextDisplay(header_text))
        container.add_item(discord.ui.Separator(visible=True))

        # Row 0: Join Channel Select
        row0 = discord.ui.ActionRow()
        join_select = discord.ui.ChannelSelect(
            placeholder="Select Join (Welcome) Text Channel...",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
        )
        join_select.callback = self._on_join_channel_selected
        row0.add_item(join_select)
        container.add_item(row0)

        # Row 1: Auto-Roles Select
        row1 = discord.ui.ActionRow()
        role_select = discord.ui.RoleSelect(
            placeholder="Select Auto-Roles upon Join (Max 3)...",
            min_values=0,
            max_values=3,
        )
        role_select.callback = self._on_auto_roles_selected
        row1.add_item(role_select)
        container.add_item(row1)

        # Row 2: Format, Edit Message, Accent Color
        row2 = discord.ui.ActionRow()
        curr_fmt = self.data.get("join_format", "basic")
        btn_fmt = discord.ui.Button(
            label=f"Format: {curr_fmt.upper()}",
            style=discord.ButtonStyle.primary if curr_fmt == "embed" else discord.ButtonStyle.secondary,
        )
        btn_fmt.callback = self._toggle_format
        row2.add_item(btn_fmt)

        btn_msg = discord.ui.Button(label="Edit Join Message", style=discord.ButtonStyle.secondary, emoji="✏️")
        btn_msg.callback = self._edit_message
        row2.add_item(btn_msg)

        btn_color = discord.ui.Button(label=f"Color: {self.data.get('join_accent_color', '#5865F2')}", style=discord.ButtonStyle.secondary, emoji="🎨")
        btn_color.callback = self._edit_color
        row2.add_item(btn_color)
        container.add_item(row2)

        # Row 3: Ping Placement, Auto-Delete & Test Greeting Button
        row3 = discord.ui.ActionRow()
        ping_mode = self.data.get("join_ping_mode", "outside")
        ping_labels = {"outside": "Ping: OUTSIDE", "inside": "Ping: INSIDE", "none": "Ping: NONE"}
        btn_ping = discord.ui.Button(
            label=ping_labels.get(ping_mode, "Ping: OUTSIDE"),
            style=discord.ButtonStyle.success if ping_mode == "outside" else (discord.ButtonStyle.primary if ping_mode == "inside" else discord.ButtonStyle.secondary),
        )
        btn_ping.callback = self._cycle_ping_mode
        row3.add_item(btn_ping)

        del_sec = self.data.get("join_auto_delete_sec", 0)
        del_label = f"Auto-Delete: {del_sec}s" if del_sec > 0 else "Auto-Delete: OFF"
        btn_del = discord.ui.Button(
            label=del_label,
            style=discord.ButtonStyle.primary if del_sec > 0 else discord.ButtonStyle.secondary,
        )
        btn_del.callback = self._cycle_auto_delete
        row3.add_item(btn_del)

        btn_test = discord.ui.Button(label="Test Welcome Message", style=discord.ButtonStyle.success, emoji="🧪")
        btn_test.callback = self._test_join_greeting
        row3.add_item(btn_test)
        container.add_item(row3)

        # Row 4: Disable & Back Button
        row4 = discord.ui.ActionRow()
        btn_disable = discord.ui.Button(label="Disable Join Greetings", style=discord.ButtonStyle.danger, emoji="✖️")
        btn_disable.callback = self._disable_join_greetings
        row4.add_item(btn_disable)

        btn_back = discord.ui.Button(label="Back to Overview", style=discord.ButtonStyle.secondary, emoji="↩️")
        btn_back.callback = self._back_to_main
        row4.add_item(btn_back)
        container.add_item(row4)

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Click 'Test Welcome Message' to see an instant real-time preview"))
        self.add_item(container)

    # --- Callbacks ---
    async def _on_join_channel_selected(self, interaction: discord.Interaction):
        select = interaction.data.get("values", [])
        ch_id = int(select[0]) if select else None
        db = await self.get_db()
        if db:
            await db.update_greetings_config(self.guild.id, join_channel_id=ch_id)
            self.invalidate_cache()
        await self.update_view(interaction)

    async def _on_auto_roles_selected(self, interaction: discord.Interaction):
        select = interaction.data.get("values", [])
        roles = [int(r) for r in select]
        db = await self.get_db()
        if db:
            await db.update_greetings_config(self.guild.id, auto_roles=roles)
            self.invalidate_cache()
        await self.update_view(interaction)

    async def _disable_join_greetings(self, interaction: discord.Interaction):
        db = await self.get_db()
        if db:
            await db.update_greetings_config(self.guild.id, join_channel_id=None)
            self.invalidate_cache()
        await self.update_view(interaction)

    async def _toggle_format(self, interaction: discord.Interaction):
        new_fmt = "embed" if self.data.get("join_format", "basic") == "basic" else "basic"
        db = await self.get_db()
        if db:
            await db.update_greetings_config(self.guild.id, join_format=new_fmt)
            self.invalidate_cache()
        await self.update_view(interaction)

    async def _edit_message(self, interaction: discord.Interaction):
        modal = GreetingsConfigModal(
            "Edit Join Message",
            "Join Message Template",
            self.data.get("join_message") or config.DEFAULT_JOIN_MESSAGE,
            "join_message",
            self,
            placeholder="e.g., **{username}** just joined **{server}**! Check {rules_channel}.",
        )
        await interaction.response.send_modal(modal)

    async def _edit_color(self, interaction: discord.Interaction):
        modal = GreetingsConfigModal(
            "Edit Join Accent Color",
            "Hex Color Code (e.g., #5865F2)",
            self.data.get("join_accent_color", "#5865F2"),
            "join_accent_color",
            self,
            placeholder="#5865F2",
        )
        await interaction.response.send_modal(modal)

    async def _cycle_ping_mode(self, interaction: discord.Interaction):
        cycle = {"outside": "inside", "inside": "none", "none": "outside"}
        new_ping = cycle.get(self.data.get("join_ping_mode", "outside"), "outside")
        db = await self.get_db()
        if db:
            await db.update_greetings_config(self.guild.id, join_ping_mode=new_ping)
            self.invalidate_cache()
        await self.update_view(interaction)

    async def _cycle_auto_delete(self, interaction: discord.Interaction):
        cycle = [0, 5, 10, 30, 60]
        curr_del = self.data.get("join_auto_delete_sec", 0)
        try:
            curr_idx = cycle.index(curr_del)
            new_del = cycle[(curr_idx + 1) % len(cycle)]
        except ValueError:
            new_del = 0

        db = await self.get_db()
        if db:
            await db.update_greetings_config(self.guild.id, join_auto_delete_sec=new_del)
            self.invalidate_cache()
        await self.update_view(interaction)

    async def _test_join_greeting(self, interaction: discord.Interaction):
        """Simulate and display a live preview of the Join (Welcome) greeting card and message."""
        await interaction.response.defer(ephemeral=True)

        from cogs.server.greetings import resolve_greeting_placeholders, apply_placeholders

        member = interaction.user if isinstance(interaction.user, discord.Member) else self.guild.get_member(interaction.user.id)
        if not member:
            await interaction.followup.send("Could not resolve member data for testing.", ephemeral=True)
            return

        # Resolve placeholders
        placeholders = resolve_greeting_placeholders(
            member=member,
            guild=self.guild,
            inviter_user=interaction.user,
            inviter_invites=3,
        )

        msg_template = self.data.get("join_message") or config.DEFAULT_JOIN_MESSAGE
        msg_text = apply_placeholders(msg_template, placeholders)

        accent_color_hex = self.data.get("join_accent_color", "#5865F2")
        accent_color = self._hex_to_color(accent_color_hex, COLOR_DEFAULT)

        file: Optional[discord.File] = None
        try:
            buf = await asyncio.wait_for(
                self.image_gen.generate_greeting_card(member, accent_color=accent_color_hex),
                timeout=5.0,
            )
            file = discord.File(buf, filename="welcome_preview.png")
        except Exception as e:
            import logging
            logging.getLogger("dexel.greetings").debug("Failed to generate welcome preview image: %s", e)

        join_format = self.data.get("join_format", "basic")
        header_prefix = "**[Test Mode] Join (Welcome) Greeting Preview:**\n"

        if file:
            embed = create_card(
                title=f"Welcome to {self.guild.name}!",
                description=f"{header_prefix}{msg_text}",
                footer=f"{self.guild.name} • {placeholders['member_count_ordinal']} Member",
                image_url="attachment://welcome_preview.png",
                color=accent_color,
            )
            await interaction.followup.send(file=file, embed=embed, ephemeral=True)
        else:
            view = create_v2_card_view(
                title=f"Welcome to {self.guild.name}!",
                description=f"{header_prefix}{msg_text}",
                footer=f"{self.guild.name} • {placeholders['member_count_ordinal']} Member",
                accent_color=accent_color,
            )
            await interaction.followup.send(view=view, ephemeral=True)

    async def _back_to_main(self, interaction: discord.Interaction):
        main_view = GreetingMainDashboardView(self.bot, self.author_id, self.guild, self.data)
        await interaction.response.edit_message(view=main_view)


# --- 3. Dedicated Leave Configuration Panel ---
class LeaveConfigView(BaseGreetingsView):
    """Detailed Components V2 configuration panel for all Leave (Goodbye) settings."""

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, data: Dict[str, Any]):
        super().__init__(bot, author_id, guild, data)
        self.image_gen = ImageGenerator()
        self.build_components()

    def build_components(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        leave_ch = f"<#{self.data['leave_channel_id']}>" if self.data.get('leave_channel_id') else "*Disabled*"
        leave_msg = self.data.get('leave_message') or config.DEFAULT_LEAVE_MESSAGE

        header_text = (
            f"### 📤 Leave (Goodbye) Configuration — {self.guild.name}\n"
            f"{EMOJI_REPLYCONT} **Target Channel**: {leave_ch}\n"
            f"{EMOJI_REPLYCONT} **Format**: `{self.data.get('leave_format', 'basic').upper()}`\n"
            f"{EMOJI_REPLYCONT} **Accent Color**: `{self.data.get('leave_accent_color', '#ED4245')}`\n"
            f"{EMOJI_REPLY} **Ping Placement**: `{self.data.get('leave_ping_mode', 'none').upper()}`\n\n"
            f"**Current Message Template**:\n_{leave_msg}_"
        )
        container.add_item(discord.ui.TextDisplay(header_text))
        container.add_item(discord.ui.Separator(visible=True))

        # Row 0: Leave Channel Select
        row0 = discord.ui.ActionRow()
        leave_select = discord.ui.ChannelSelect(
            placeholder="Select Leave (Goodbye) Text Channel...",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
        )
        leave_select.callback = self._on_leave_channel_selected
        row0.add_item(leave_select)
        container.add_item(row0)

        # Row 1: Format, Edit Message, Accent Color
        row1 = discord.ui.ActionRow()
        curr_fmt = self.data.get("leave_format", "basic")
        btn_fmt = discord.ui.Button(
            label=f"Format: {curr_fmt.upper()}",
            style=discord.ButtonStyle.primary if curr_fmt == "embed" else discord.ButtonStyle.secondary,
        )
        btn_fmt.callback = self._toggle_format
        row1.add_item(btn_fmt)

        btn_msg = discord.ui.Button(label="Edit Leave Message", style=discord.ButtonStyle.secondary, emoji="✏️")
        btn_msg.callback = self._edit_message
        row1.add_item(btn_msg)

        btn_color = discord.ui.Button(label=f"Color: {self.data.get('leave_accent_color', '#ED4245')}", style=discord.ButtonStyle.secondary, emoji="🎨")
        btn_color.callback = self._edit_color
        row1.add_item(btn_color)
        container.add_item(row1)

        # Row 2: Ping Mode & Test Goodbye Button
        row2 = discord.ui.ActionRow()
        ping_mode = self.data.get("leave_ping_mode", "none")
        ping_labels = {"none": "Ping: NONE", "inside": "Ping: INSIDE", "outside": "Ping: OUTSIDE"}
        btn_ping = discord.ui.Button(
            label=ping_labels.get(ping_mode, "Ping: NONE"),
            style=discord.ButtonStyle.secondary,
        )
        btn_ping.callback = self._cycle_ping_mode
        row2.add_item(btn_ping)

        btn_test = discord.ui.Button(label="Test Goodbye Message", style=discord.ButtonStyle.danger, emoji="🧪")
        btn_test.callback = self._test_leave_greeting
        row2.add_item(btn_test)
        container.add_item(row2)

        # Row 3: Disable & Back Button
        row3 = discord.ui.ActionRow()
        btn_disable = discord.ui.Button(label="Disable Leave Greetings", style=discord.ButtonStyle.danger, emoji="✖️")
        btn_disable.callback = self._disable_leave_greetings
        row3.add_item(btn_disable)

        btn_back = discord.ui.Button(label="Back to Overview", style=discord.ButtonStyle.secondary, emoji="↩️")
        btn_back.callback = self._back_to_main
        row3.add_item(btn_back)
        container.add_item(row3)

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Click 'Test Goodbye Message' to see an instant real-time preview"))
        self.add_item(container)

    # --- Callbacks ---
    async def _on_leave_channel_selected(self, interaction: discord.Interaction):
        select = interaction.data.get("values", [])
        ch_id = int(select[0]) if select else None
        db = await self.get_db()
        if db:
            await db.update_greetings_config(self.guild.id, leave_channel_id=ch_id)
            self.invalidate_cache()
        await self.update_view(interaction)

    async def _disable_leave_greetings(self, interaction: discord.Interaction):
        db = await self.get_db()
        if db:
            await db.update_greetings_config(self.guild.id, leave_channel_id=None)
            self.invalidate_cache()
        await self.update_view(interaction)

    async def _toggle_format(self, interaction: discord.Interaction):
        new_fmt = "embed" if self.data.get("leave_format", "basic") == "basic" else "basic"
        db = await self.get_db()
        if db:
            await db.update_greetings_config(self.guild.id, leave_format=new_fmt)
            self.invalidate_cache()
        await self.update_view(interaction)

    async def _edit_message(self, interaction: discord.Interaction):
        modal = GreetingsConfigModal(
            "Edit Leave Message",
            "Leave Message Template",
            self.data.get("leave_message") or config.DEFAULT_LEAVE_MESSAGE,
            "leave_message",
            self,
            placeholder="e.g., **{username}** has left **{server}**.",
        )
        await interaction.response.send_modal(modal)

    async def _edit_color(self, interaction: discord.Interaction):
        modal = GreetingsConfigModal(
            "Edit Leave Accent Color",
            "Hex Color Code (e.g., #ED4245)",
            self.data.get("leave_accent_color", "#ED4245"),
            "leave_accent_color",
            self,
            placeholder="#ED4245",
        )
        await interaction.response.send_modal(modal)

    async def _cycle_ping_mode(self, interaction: discord.Interaction):
        cycle = {"none": "inside", "inside": "outside", "outside": "none"}
        new_ping = cycle.get(self.data.get("leave_ping_mode", "none"), "none")
        db = await self.get_db()
        if db:
            await db.update_greetings_config(self.guild.id, leave_ping_mode=new_ping)
            self.invalidate_cache()
        await self.update_view(interaction)

    async def _test_leave_greeting(self, interaction: discord.Interaction):
        """Simulate and display a live preview of the Leave (Goodbye) greeting card and message."""
        await interaction.response.defer(ephemeral=True)

        from cogs.server.greetings import resolve_greeting_placeholders, apply_placeholders

        member = interaction.user if isinstance(interaction.user, discord.Member) else self.guild.get_member(interaction.user.id)
        if not member:
            await interaction.followup.send("Could not resolve member data for testing.", ephemeral=True)
            return

        placeholders = resolve_greeting_placeholders(member=member, guild=self.guild)

        msg_template = self.data.get("leave_message") or config.DEFAULT_LEAVE_MESSAGE
        msg_text = apply_placeholders(msg_template, placeholders)

        accent_color_hex = self.data.get("leave_accent_color", "#ED4245")
        accent_color = self._hex_to_color(accent_color_hex, COLOR_DEFAULT)

        file: Optional[discord.File] = None
        try:
            buf = await asyncio.wait_for(
                self.image_gen.generate_greeting_card(member, accent_color=accent_color_hex),
                timeout=5.0,
            )
            file = discord.File(buf, filename="leave_preview.png")
        except Exception as e:
            import logging
            logging.getLogger("dexel.greetings").debug("Failed to generate leave preview image: %s", e)

        leave_format = self.data.get("leave_format", "basic")
        header_prefix = "**[Test Mode] Leave (Goodbye) Greeting Preview:**\n"

        if file:
            embed = create_card(
                title=f"Goodbye from {self.guild.name}",
                description=f"{header_prefix}{msg_text}",
                footer=f"{self.guild.name} • Member #{placeholders['member_count']} (Test Preview)",
                image_url="attachment://leave_preview.png",
                color=accent_color,
            )
            await interaction.followup.send(file=file, embed=embed, ephemeral=True)
        else:
            view = create_v2_card_view(
                title=f"Goodbye from {self.guild.name}",
                description=f"{header_prefix}{msg_text}",
                footer=f"{self.guild.name} • Member #{placeholders['member_count']} (Test Preview)",
                accent_color=accent_color,
            )
            await interaction.followup.send(view=view, ephemeral=True)

    async def _back_to_main(self, interaction: discord.Interaction):
        main_view = GreetingMainDashboardView(self.bot, self.author_id, self.guild, self.data)
        await interaction.response.edit_message(view=main_view)


async def setup(bot: commands.Bot) -> None:
    pass
