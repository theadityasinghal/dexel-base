from __future__ import annotations

import io
import math
import random
import logging
from collections import Counter
from datetime import datetime, date, timedelta, timezone
from typing import Optional, List, Dict, Any, Tuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

import matplotlib
matplotlib.use("Agg")  # Non-interactive backend for server rendering
import matplotlib.pyplot as plt

from utils.activity_cache import activity_cache, point_weight
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_view,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)

logger = logging.getLogger("dexel.activity")


class LeaderboardPaginator(ModernV2LayoutView):
    """Components V2 Interactive paginator view for activity leaderboard."""

    def __init__(
        self,
        items: List[str],
        author_id: int,
        per_page: int = 10,
        title: str = "Activity Leaderboard",
        caller_rank_str: str = "Unranked",
        caller_score: float = 0.0
    ):
        super().__init__(timeout=120)
        self.items = items
        self.author_id = author_id
        self.per_page = per_page
        self.title = title
        self.caller_rank_str = caller_rank_str
        self.caller_score = caller_score
        self.current_page = 0
        self.total_pages = math.ceil(len(items) / per_page) if items else 1
        self._build_layout()

    def _build_layout(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay(f"### 📊 {self.title}"))
        container.add_item(discord.ui.Separator(visible=True))

        start_idx = self.current_page * self.per_page
        end_idx = start_idx + self.per_page
        page_items = self.items[start_idx:end_idx]

        if not page_items:
            container.add_item(discord.ui.TextDisplay("*No activity recorded for this timeframe.*"))
        else:
            container.add_item(discord.ui.TextDisplay("\n".join(page_items)))

        container.add_item(discord.ui.Separator(visible=True))

        # Nav Row inside container
        nav_row = discord.ui.ActionRow()
        prev_btn = discord.ui.Button(
            label="◀",
            style=discord.ButtonStyle.secondary,
            disabled=(self.current_page == 0),
            custom_id="lb_prev",
        )
        prev_btn.callback = self._on_prev
        nav_row.add_item(prev_btn)

        page_btn = discord.ui.Button(
            label=f"{self.current_page + 1} / {self.total_pages}",
            style=discord.ButtonStyle.secondary,
            disabled=True,
            custom_id="lb_count",
        )
        nav_row.add_item(page_btn)

        next_btn = discord.ui.Button(
            label="▶",
            style=discord.ButtonStyle.secondary,
            disabled=(self.current_page >= self.total_pages - 1),
            custom_id="lb_next",
        )
        next_btn.callback = self._on_next
        nav_row.add_item(next_btn)

        container.add_item(nav_row)
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay(f"-# Your Position: {self.caller_rank_str} ({self.caller_score:,.0f} pts)"))

        self.add_item(container)

    async def _on_prev(self, interaction: discord.Interaction):
        if self.current_page > 0:
            self.current_page -= 1
            self._build_layout()
            await interaction.response.edit_message(view=self)

    async def _on_next(self, interaction: discord.Interaction):
        if self.current_page < self.total_pages - 1:
            self.current_page += 1
            self._build_layout()
            await interaction.response.edit_message(view=self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the command user can use these buttons.", ephemeral=True)
            return False
        return True


# --- Configuration Modals & Views ---

async def _refresh_parent_panel(parent_view) -> None:
    """Safely re-render the parent dashboard panel after a config change (config-panel pattern)."""
    if parent_view is None:
        return
    try:
        parent_view._build_layout()
        if parent_view.message:
            await parent_view.message.edit(view=parent_view)
    except Exception:
        pass


class SetWindowModal(discord.ui.Modal, title="Set Activity Window"):
    days_input = discord.ui.TextInput(
        label="Activity Window Duration (Days)",
        placeholder="Enter number of days (7 to 30)",
        min_length=1,
        max_length=2,
        required=True
    )

    def __init__(self, bot: commands.Bot, current_days: int, parent_view: Optional["ActivityConfigDashboardView"] = None):
        super().__init__()
        self.bot = bot
        self.parent_view = parent_view
        self.days_input.default = str(current_days)

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not self.bot.db_manager:
            return

        try:
            val = int(self.days_input.value.strip())
            if val < 7 or val > 30:
                await interaction.response.send_message("Window duration must be between 7 and 30 days.", ephemeral=True)
                return
        except ValueError:
            await interaction.response.send_message("Please enter a valid integer between 7 and 30.", ephemeral=True)
            return

        await self.bot.db_manager.set_activity_window_days(guild.id, val)
        activity_cache.guild_settings[guild.id]["activity_window_days"] = val

        await interaction.response.send_message(
            f"Activity window updated to **{val} days**.", ephemeral=True
        )
        await _refresh_parent_panel(self.parent_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.exception("Error in SetWindowModal", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("Something went wrong saving the window. Please try again.", ephemeral=True)
        except Exception:
            pass


class AddRolePointsModal(discord.ui.Modal):
    points_input = discord.ui.TextInput(
        label="Required Activity Points",
        placeholder="e.g., 100",
        min_length=1,
        max_length=8,
        required=True
    )

    def __init__(self, bot: commands.Bot, role: discord.Role, parent_view: Optional["ActivityConfigDashboardView"] = None):
        super().__init__(title=f"Points for {role.name[:20]}")
        self.bot = bot
        self.role = role
        self.parent_view = parent_view
        current_req = activity_cache.role_tiers.get(role.guild.id, {}).get(role.id)
        if current_req:
            self.points_input.default = str(current_req)

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not self.bot.db_manager:
            return

        try:
            pts = int(self.points_input.value.strip())
            if pts <= 0:
                await interaction.response.send_message("Required points must be a positive integer.", ephemeral=True)
                return
        except ValueError:
            await interaction.response.send_message("Please enter a valid number.", ephemeral=True)
            return

        await self.bot.db_manager.add_activity_role_tier(guild.id, self.role.id, pts)
        activity_cache.role_tiers[guild.id][self.role.id] = pts

        await interaction.response.send_message(
            f"Activity tier updated: {self.role.mention} now requires {pts:,} points.",
            ephemeral=True,
        )
        await _refresh_parent_panel(self.parent_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.exception("Error in AddRolePointsModal", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("Something went wrong saving the tier. Please try again.", ephemeral=True)
        except Exception:
            pass


class AddRoleSelectView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, parent_view: Optional["ActivityConfigDashboardView"] = None):
        super().__init__(timeout=120)
        self.bot = bot
        self.parent_view = parent_view
        self._build_layout()

    def _build_layout(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### Add Activity Role Tier\nSelect a role from the dropdown below to configure required activity points."))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        role_select = discord.ui.RoleSelect(placeholder="Select a role to add/update as a tier...", custom_id="actx_addtier_select")
        role_select.callback = self._on_select_role
        row.add_item(role_select)
        container.add_item(row)
        self.add_item(container)

    async def _on_select_role(self, interaction: discord.Interaction):
        values = (interaction.data or {}).get("values", []) if isinstance(interaction.data, dict) else []
        if not values:
            return
        role_id = int(values[0])
        role = interaction.guild.get_role(role_id) if interaction.guild else None
        if not role:
            await interaction.response.send_message("Role not found.", ephemeral=True)
            return
        modal = AddRolePointsModal(self.bot, role, parent_view=self.parent_view)
        await interaction.response.send_modal(modal)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: Any) -> None:
        logger.exception("Error in AddRoleSelectView", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("Something went wrong. Please try again from `/activity config`.", ephemeral=True)
        except Exception:
            pass


class RemoveRoleSelectView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, parent_view: Optional["ActivityConfigDashboardView"] = None):
        super().__init__(timeout=120)
        self.bot = bot
        self.guild = guild
        self.parent_view = parent_view
        self._build_layout()

    def _build_layout(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### Remove Activity Role Tier\nSelect a configured role tier to remove it from activity rewards."))
        container.add_item(discord.ui.Separator(visible=True))

        role_tiers = sorted(activity_cache.role_tiers.get(self.guild.id, {}).items(), key=lambda x: x[1], reverse=True)
        options = []
        for r_id, req in role_tiers:
            role = self.guild.get_role(r_id)
            if role:
                options.append(discord.SelectOption(
                    label=role.name,
                    value=str(role.id),
                    description=f"Requires {req:,} points"
                ))

        if not options:
            options.append(discord.SelectOption(label="No role tiers configured", value="none", default=True))

        row = discord.ui.ActionRow()
        select_component = discord.ui.Select(
            placeholder="Select a role tier to remove...",
            options=options[:25],
            disabled=(options[0].value == "none"),
            custom_id="actx_rmtier_select",
        )
        select_component.callback = self.on_remove_select
        row.add_item(select_component)
        container.add_item(row)
        self.add_item(container)

    async def on_remove_select(self, interaction: discord.Interaction):
        values = (interaction.data or {}).get("values", []) if isinstance(interaction.data, dict) else []
        if not values or values[0] == "none":
            return

        role_id = int(values[0])
        role = self.guild.get_role(role_id)
        role_name = role.name if role else f"ID {role_id}"

        await self.bot.db_manager.remove_activity_role_tier(self.guild.id, role_id)
        activity_cache.role_tiers[self.guild.id].pop(role_id, None)

        view = create_v2_card_view(
            title="Activity Role Tier Removed",
            description=f"Removed activity tier **{role_name}**.",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.response.send_message(view=view, ephemeral=True)
        await _refresh_parent_panel(self.parent_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: Any) -> None:
        logger.exception("Error in RemoveRoleSelectView", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("Something went wrong. Please try again from `/activity config`.", ephemeral=True)
        except Exception:
            pass


class BlacklistChannelSelectView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, parent_view: Optional["ActivityConfigDashboardView"] = None):
        super().__init__(timeout=120)
        self.bot = bot
        self.guild = guild
        self.parent_view = parent_view
        self._build_layout()

    def _build_layout(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### Blacklist Channel\nSelect a text or voice channel to toggle activity tracking blacklist."))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        chan_select = discord.ui.ChannelSelect(placeholder="Select a text/voice channel to toggle blacklist...", custom_id="actx_blchan_select")
        chan_select.callback = self._on_select_channel
        row.add_item(chan_select)
        container.add_item(row)
        self.add_item(container)

    async def _on_select_channel(self, interaction: discord.Interaction):
        values = (interaction.data or {}).get("values", []) if isinstance(interaction.data, dict) else []
        if not values or not self.bot.db_manager:
            return

        c_id = int(values[0])
        guild_id = self.guild.id

        blacklisted = activity_cache.blacklists[guild_id]["channels"]
        if c_id in blacklisted:
            await self.bot.db_manager.remove_activity_blacklist(guild_id, c_id, "channel")
            blacklisted.discard(c_id)
            msg = f"Removed <#{c_id}> from activity blacklist."
        else:
            await self.bot.db_manager.add_activity_blacklist(guild_id, c_id, "channel")
            blacklisted.add(c_id)
            msg = f"Added <#{c_id}> to activity blacklist."

        view = create_v2_card_view(
            title="Activity Channel Blacklist",
            description=msg,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.response.send_message(view=view, ephemeral=True)
        await _refresh_parent_panel(self.parent_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: Any) -> None:
        logger.exception("Error in BlacklistChannelSelectView", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("Something went wrong. Please try again from `/activity config`.", ephemeral=True)
        except Exception:
            pass


class BlacklistRoleSelectView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, parent_view: Optional["ActivityConfigDashboardView"] = None):
        super().__init__(timeout=120)
        self.bot = bot
        self.guild = guild
        self.parent_view = parent_view
        self.selected_role: Optional[discord.Role] = None
        self._build_layout()

    def _build_layout(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### Blacklist Role\nSelect a role, then choose whether to blacklist from Text or VC points."))
        container.add_item(discord.ui.Separator(visible=True))

        row1 = discord.ui.ActionRow()
        role_select = discord.ui.RoleSelect(placeholder="Select a role to toggle blacklist...", custom_id="actx_blrole_select")
        role_select.callback = self._on_select_role
        row1.add_item(role_select)
        container.add_item(row1)

        if self.selected_role:
            row2 = discord.ui.ActionRow()
            text_btn = discord.ui.Button(label="Toggle Text Blacklist", style=discord.ButtonStyle.primary, custom_id="actx_blrole_text")
            text_btn.callback = self.toggle_text
            row2.add_item(text_btn)

            vc_btn = discord.ui.Button(label="Toggle VC Blacklist", style=discord.ButtonStyle.secondary, custom_id="actx_blrole_vc")
            vc_btn.callback = self.toggle_vc
            row2.add_item(vc_btn)
            container.add_item(row2)

        self.add_item(container)

    async def _on_select_role(self, interaction: discord.Interaction):
        values = (interaction.data or {}).get("values", []) if isinstance(interaction.data, dict) else []
        if values:
            role_id = int(values[0])
            self.selected_role = self.guild.get_role(role_id)
            self._build_layout()
            await interaction.response.edit_message(view=self)

    async def toggle_text(self, interaction: discord.Interaction):
        if not self.selected_role or not self.bot.db_manager:
            await interaction.response.send_message("Please select a role from the dropdown first!", ephemeral=True)
            return

        role = self.selected_role
        guild_id = self.guild.id
        blacklisted = activity_cache.blacklists[guild_id]["text_roles"]

        if role.id in blacklisted:
            await self.bot.db_manager.remove_activity_blacklist(guild_id, role.id, "text_role")
            blacklisted.discard(role.id)
            msg = f"Removed {role.mention} from text activity blacklist."
        else:
            await self.bot.db_manager.add_activity_blacklist(guild_id, role.id, "text_role")
            blacklisted.add(role.id)
            msg = f"Added {role.mention} to text activity blacklist."

        view = create_v2_card_view(title="Role Blacklist Updated", description=msg, accent_color=COLOR_DEFAULT)
        await interaction.response.send_message(view=view, ephemeral=True)
        await _refresh_parent_panel(self.parent_view)

    async def toggle_vc(self, interaction: discord.Interaction):
        if not self.selected_role or not self.bot.db_manager:
            await interaction.response.send_message("Please select a role from the dropdown first!", ephemeral=True)
            return

        role = self.selected_role
        guild_id = self.guild.id
        blacklisted = activity_cache.blacklists[guild_id]["vc_roles"]

        if role.id in blacklisted:
            await self.bot.db_manager.remove_activity_blacklist(guild_id, role.id, "vc_role")
            blacklisted.discard(role.id)
            msg = f"Removed {role.mention} from VC activity blacklist."
        else:
            await self.bot.db_manager.add_activity_blacklist(guild_id, role.id, "vc_role")
            blacklisted.add(role.id)
            msg = f"Added {role.mention} to VC activity blacklist."

        view = create_v2_card_view(title="Role Blacklist Updated", description=msg, accent_color=COLOR_DEFAULT)
        await interaction.response.send_message(view=view, ephemeral=True)
        await _refresh_parent_panel(self.parent_view)


class AddMultiplierModal(discord.ui.Modal):
    multiplier_input = discord.ui.TextInput(
        label="Point Multiplier (0.1x - 5.0x)",
        placeholder="e.g. 1.5",
        min_length=1,
        max_length=6,
        required=True,
    )

    def __init__(self, bot: commands.Bot, target_id: int, name: str, mult_type: str, parent_view: Optional["ActivityConfigDashboardView"] = None):
        super().__init__(title=f"Multiplier for {name[:20]}")
        self.bot = bot
        self.target_id = target_id
        self.target_name = name
        self.mult_type = mult_type
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not self.bot.db_manager:
            return

        try:
            val = float(self.multiplier_input.value.strip().replace("x", "").replace("X", ""))
            if val < 0.1 or val > 5.0:
                view = create_v2_card_view(
                    title="Invalid Multiplier",
                    description="Point multipliers must be between `0.1x` and `5.0x`.",
                    accent_color=COLOR_DEFAULT,
                )
                await interaction.response.send_message(view=view, ephemeral=True)
                return
        except ValueError:
            view = create_v2_card_view(
                title="Invalid Input",
                description="Please enter a valid decimal number (e.g. `1.5` or `2.0`).",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        await self.bot.db_manager.add_activity_multiplier(guild.id, self.target_id, self.mult_type, val)
        if self.mult_type == "channel":
            activity_cache.multipliers[guild.id]["channels"][self.target_id] = val
        elif self.mult_type == "role":
            activity_cache.multipliers[guild.id]["roles"][self.target_id] = val
        elif self.mult_type in ("text", "voice", "base"):
            activity_cache.multipliers[guild.id][self.mult_type] = val

        view = create_v2_card_view(
            title="Multiplier Configured",
            description=f"Successfully set multiplier for **{self.target_name}** to **{val}x**.",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.response.send_message(view=view, ephemeral=True)
        await _refresh_parent_panel(self.parent_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.exception("Error in AddMultiplierModal", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("Something went wrong saving the multiplier. Please try again.", ephemeral=True)
        except Exception:
            pass


class MultiplierChannelSelectView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, parent_view: Optional["ActivityConfigDashboardView"] = None):
        super().__init__(timeout=120)
        self.bot = bot
        self.guild = guild
        self.parent_view = parent_view
        self._build_layout()

    def _build_layout(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### Set Channel Multiplier\nSelect a channel to set its custom point multiplier."))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        chan_select = discord.ui.ChannelSelect(placeholder="Select a channel to set multiplier...", custom_id="actx_multchan_select")
        chan_select.callback = self._on_select_channel
        row.add_item(chan_select)
        container.add_item(row)
        self.add_item(container)

    async def _on_select_channel(self, interaction: discord.Interaction):
        values = (interaction.data or {}).get("values", []) if isinstance(interaction.data, dict) else []
        if not values:
            return
        c_id = int(values[0])
        channel = self.guild.get_channel(c_id)
        name = f"#{channel.name}" if channel else f"ID {c_id}"
        modal = AddMultiplierModal(self.bot, c_id, name, "channel", parent_view=self.parent_view)
        await interaction.response.send_modal(modal)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: Any) -> None:
        logger.exception("Error in MultiplierChannelSelectView", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("Something went wrong. Please try again from `/activity config`.", ephemeral=True)
        except Exception:
            pass


class MultiplierRoleSelectView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, parent_view: Optional["ActivityConfigDashboardView"] = None):
        super().__init__(timeout=120)
        self.bot = bot
        self.guild = guild
        self.parent_view = parent_view
        self._build_layout()

    def _build_layout(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### Set Role Multiplier\nSelect a role to set its custom point multiplier."))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        role_select = discord.ui.RoleSelect(placeholder="Select a role to set multiplier...", custom_id="actx_multrole_select")
        role_select.callback = self._on_select_role
        row.add_item(role_select)
        container.add_item(row)
        self.add_item(container)

    async def _on_select_role(self, interaction: discord.Interaction):
        values = (interaction.data or {}).get("values", []) if isinstance(interaction.data, dict) else []
        if not values:
            return
        r_id = int(values[0])
        role = self.guild.get_role(r_id)
        name = f"@{role.name}" if role else f"ID {r_id}"
        modal = AddMultiplierModal(self.bot, r_id, name, "role", parent_view=self.parent_view)
        await interaction.response.send_modal(modal)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: Any) -> None:
        logger.exception("Error in MultiplierRoleSelectView", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("Something went wrong. Please try again from `/activity config`.", ephemeral=True)
        except Exception:
            pass


class ActivityConfigDashboardView(ModernV2LayoutView):
    """Components V2 paginated control panel view for /activity config."""

    PAGES = ("main", "roles", "blacklist", "multipliers")

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, page: str = "main"):
        super().__init__(timeout=300)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.message: Optional[discord.Message] = None
        self.page = page if page in self.PAGES else "main"
        self._build_layout()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the admin who ran `/activity config` can use this control panel.",
                ephemeral=True,
            )
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: Any) -> None:
        logger.exception("Error in ActivityConfigDashboardView", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Something went wrong in the control panel. Please re-run `/activity config`.",
                    ephemeral=True,
                )
        except Exception:
            pass

    def _add_header(self, container: discord.ui.Container, title: str) -> None:
        if self.guild.icon:
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(f"### {title}"),
                    accessory=discord.ui.Thumbnail(self.guild.icon.url),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(f"### {title}"))
        container.add_item(discord.ui.Separator(visible=True))

    def _add_button(
        self,
        row: discord.ui.ActionRow,
        label: str,
        callback,
        custom_id: str,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    ) -> None:
        btn = discord.ui.Button(label=label, style=style, custom_id=custom_id)
        btn.callback = callback
        row.add_item(btn)

    async def _safe_edit(self, interaction: discord.Interaction) -> None:
        """Edit the panel message with fallbacks (config-panel pattern)."""
        try:
            if not interaction.response.is_done():
                await interaction.response.edit_message(view=self)
            elif self.message:
                await self.message.edit(view=self)
            elif interaction.message:
                await interaction.message.edit(view=self)
        except (discord.NotFound, discord.HTTPException):
            try:
                if self.message:
                    await self.message.edit(view=self)
                elif interaction.message:
                    await interaction.message.edit(view=self)
            except Exception:
                pass

    def _build_layout(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        if self.page == "main":
            self._build_main_page(container)
        elif self.page == "roles":
            self._build_roles_page(container)
        elif self.page == "blacklist":
            self._build_blacklist_page(container)
        elif self.page == "multipliers":
            self._build_multipliers_page(container)

        self.add_item(container)

    # --- Page: Main Menu ---
    def _build_main_page(self, container: discord.ui.Container) -> None:
        self._add_header(container, f"Activity Control Panel — {self.guild.name}")

        guild_id = self.guild.id
        settings = activity_cache.get_settings(guild_id)
        window_days = settings.get("activity_window_days", 7)
        remove_old = settings.get("remove_old_roles", False)

        role_tiers = activity_cache.role_tiers.get(guild_id, {})
        blacklists = activity_cache.blacklists[guild_id]
        mults = activity_cache.multipliers[guild_id]

        n_chans = len(blacklists["channels"])
        n_text_roles = len(blacklists["text_roles"])
        n_vc_roles = len(blacklists["vc_roles"])
        n_chan_mults = len(mults["channels"])
        n_role_mults = len(mults["roles"])

        container.add_item(discord.ui.TextDisplay(
            "**What is activity tracking?**\n"
            "Dexel awards activity points whenever members chat (1 point per message, at most once a minute) "
            "or stay in voice channels with others (points per minute). Points are counted over a rolling "
            f"window of the last **{window_days} days** — older activity expires automatically."
        ))
        container.add_item(discord.ui.TextDisplay(
            "**What each section does**\n"
            f"{EMOJI_REPLYCONT} **Set Window** — change how many days the rolling window covers "
            "(7 to 30). Leaderboards, tiers, profiles and graphs all use this window. "
            f"Currently **{window_days} days**.\n"
            f"{EMOJI_REPLYCONT} **Manage Roles** — define role reward tiers: automatic roles given to "
            f"members who reach a point threshold. Currently **{len(role_tiers)}** tier(s)"
            f"{' with old-tier stripping enabled' if remove_old else ''}.\n"
            f"{EMOJI_REPLYCONT} **Blacklist** — exclude channels or roles from tracking. Currently "
            f"**{n_chans}** channel(s), **{n_text_roles}** text-role and **{n_vc_roles}** VC-role blacklist(s).\n"
            f"{EMOJI_REPLY} **Multipliers** — scale how fast points are earned. Base applies to "
            "everything, Text/Voice apply per source, and channel/role multipliers stack on top. "
            f"Currently: {n_chan_mults} channel and {n_role_mults} role multiplier(s)."
        ))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        self._add_button(row, "Set Window", self.btn_set_window, "actx_main_window", discord.ButtonStyle.primary)
        self._add_button(row, "Manage Roles", self.btn_goto_roles, "actx_main_roles")
        self._add_button(row, "Blacklist", self.btn_goto_blacklist, "actx_main_blacklist")
        self._add_button(row, "Multipliers", self.btn_goto_multipliers, "actx_main_multipliers")
        container.add_item(row)

    # --- Page: Manage Roles ---
    def _build_roles_page(self, container: discord.ui.Container) -> None:
        self._add_header(container, "Activity Roles — Manage Tiers")

        guild_id = self.guild.id
        settings = activity_cache.get_settings(guild_id)
        remove_old = settings.get("remove_old_roles", False)

        role_tiers = sorted(activity_cache.role_tiers.get(guild_id, {}).items(), key=lambda x: x[1], reverse=True)
        tier_lines = []
        for i, (r_id, req) in enumerate(role_tiers):
            r_obj = self.guild.get_role(r_id)
            if r_obj:
                prefix = EMOJI_REPLY if i == len(role_tiers) - 1 else EMOJI_REPLYCONT
                tier_lines.append(f"{prefix} {r_obj.mention} — `{req:,} points`")
        tiers_str = "\n".join(tier_lines) if tier_lines else f"{EMOJI_REPLY} *No tiers configured yet.*"

        container.add_item(discord.ui.TextDisplay(
            f"**Old Role Stripping:** **{'Enabled — when a member earns a higher tier, lower tier roles are removed' if remove_old else 'Disabled — members keep every tier role they have earned'}**"
        ))
        container.add_item(discord.ui.TextDisplay(
            f"**Configured Role Tiers**\n{tiers_str}\n\n"
            "The bot re-evaluates tiers as members earn points and once an hour. "
            "Make sure the bot's role is **above** the tier roles so it can assign them."
        ))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        strip_btn = discord.ui.Button(
            label=f"Strip Old Roles: {'ON' if remove_old else 'OFF'}",
            style=discord.ButtonStyle.success if remove_old else discord.ButtonStyle.secondary,
            custom_id="actx_roles_strip",
        )
        strip_btn.callback = self.btn_toggle_old
        row.add_item(strip_btn)

        self._add_button(row, "Add Role Tier", self.btn_add_tier, "actx_roles_add", discord.ButtonStyle.primary)
        self._add_button(row, "Remove Role Tier", self.btn_remove_tier, "actx_roles_remove", discord.ButtonStyle.danger)
        container.add_item(row)

        back_row = discord.ui.ActionRow()
        self._add_button(back_row, "Main Menu", self.btn_goto_main, "actx_roles_back")
        container.add_item(back_row)

    # --- Page: Blacklist ---
    def _build_blacklist_page(self, container: discord.ui.Container) -> None:
        self._add_header(container, "Activity Blacklists")

        blacklists = activity_cache.blacklists[self.guild.id]
        chan_str = ", ".join(f"<#{cid}>" for cid in blacklists["channels"]) or "*None*"
        text_role_str = ", ".join(f"<@&{rid}>" for rid in blacklists["text_roles"]) or "*None*"
        vc_role_str = ", ".join(f"<@&{rid}>" for rid in blacklists["vc_roles"]) or "*None*"

        container.add_item(discord.ui.TextDisplay(
            f"{EMOJI_REPLYCONT} **Channels** (skip tracking entirely): {chan_str}\n"
            f"{EMOJI_REPLYCONT} **Text Roles:** {text_role_str}\n"
            f"{EMOJI_REPLY} **VC Roles:** {vc_role_str}"
        ))
        container.add_item(discord.ui.TextDisplay(
            "Blacklisted channels are excluded from activity tracking entirely (both text and voice). "
            "Text/VC role blacklists only exclude that one activity source for members holding the role — "
            "useful for staff or bot roles you do not want on the leaderboard."
        ))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        self._add_button(row, "Blacklist Channel", self.btn_black_chan, "actx_black_chan")
        self._add_button(row, "Blacklist Role", self.btn_black_role, "actx_black_role")
        container.add_item(row)

        back_row = discord.ui.ActionRow()
        self._add_button(back_row, "Main Menu", self.btn_goto_main, "actx_black_back")
        container.add_item(back_row)

    # --- Page: Multipliers ---
    def _build_multipliers_page(self, container: discord.ui.Container) -> None:
        self._add_header(container, "Activity Point Multipliers")

        mults = activity_cache.multipliers[self.guild.id]
        chan_mults = ", ".join(f"<#{cid}>: **{val}x**" for cid, val in mults["channels"].items()) or "*None*"
        role_mults = ", ".join(f"<@&{rid}>: **{val}x**" for rid, val in mults["roles"].items()) or "*None*"

        container.add_item(discord.ui.TextDisplay(
            "Every point award is multiplied by Base, then Text or Voice, then the member's highest "
            "role multiplier, then the channel multiplier. Example: with Base 1.0x, Text 2.0x and a "
            "role at 1.5x, each message is worth 3 points."
        ))
        container.add_item(discord.ui.TextDisplay(
            f"{EMOJI_REPLYCONT} Base: **{mults.get('base', 1.0)}x**\n"
            f"{EMOJI_REPLYCONT} Text: **{mults.get('text', 1.0)}x**\n"
            f"{EMOJI_REPLYCONT} Voice: **{mults.get('voice', 1.0)}x**\n"
            f"{EMOJI_REPLYCONT} Channels: {chan_mults}\n"
            f"{EMOJI_REPLY} Roles: {role_mults}"
        ))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        self._add_button(row, "Base x", self.btn_mult_base, "actx_mult_base")
        self._add_button(row, "Text x", self.btn_mult_text, "actx_mult_text")
        self._add_button(row, "Voice x", self.btn_mult_voice, "actx_mult_voice")
        self._add_button(row, "Channel x", self.btn_mult_chan, "actx_mult_chan")
        self._add_button(row, "Role x", self.btn_mult_role, "actx_mult_role")
        container.add_item(row)

        back_row = discord.ui.ActionRow()
        self._add_button(back_row, "Main Menu", self.btn_goto_main, "actx_mult_back")
        container.add_item(back_row)

    # --- Navigation ---
    async def _goto(self, interaction: discord.Interaction, page: str) -> None:
        self.page = page
        self._build_layout()
        await self._safe_edit(interaction)

    async def btn_goto_main(self, interaction: discord.Interaction):
        await self._goto(interaction, "main")

    async def btn_goto_roles(self, interaction: discord.Interaction):
        await self._goto(interaction, "roles")

    async def btn_goto_blacklist(self, interaction: discord.Interaction):
        await self._goto(interaction, "blacklist")

    async def btn_goto_multipliers(self, interaction: discord.Interaction):
        await self._goto(interaction, "multipliers")

    # --- Actions ---
    async def btn_set_window(self, interaction: discord.Interaction):
        settings = activity_cache.get_settings(self.guild.id)
        modal = SetWindowModal(self.bot, settings.get("activity_window_days", 7), parent_view=self)
        await interaction.response.send_modal(modal)

    async def btn_toggle_old(self, interaction: discord.Interaction):
        if not self.bot.db_manager:
            return

        settings = activity_cache.get_settings(self.guild.id)
        new_val = not settings.get("remove_old_roles", False)

        await self.bot.db_manager.set_remove_old_roles(self.guild.id, new_val)
        activity_cache.guild_settings[self.guild.id]["remove_old_roles"] = new_val

        self._build_layout()
        await self._safe_edit(interaction)

    async def btn_add_tier(self, interaction: discord.Interaction):
        view = AddRoleSelectView(self.bot, parent_view=self)
        await interaction.response.send_message(view=view, ephemeral=True)

    async def btn_remove_tier(self, interaction: discord.Interaction):
        view = RemoveRoleSelectView(self.bot, self.guild, parent_view=self)
        await interaction.response.send_message(view=view, ephemeral=True)

    async def btn_black_chan(self, interaction: discord.Interaction):
        view = BlacklistChannelSelectView(self.bot, self.guild, parent_view=self)
        await interaction.response.send_message(view=view, ephemeral=True)

    async def btn_black_role(self, interaction: discord.Interaction):
        view = BlacklistRoleSelectView(self.bot, self.guild, parent_view=self)
        await interaction.response.send_message(view=view, ephemeral=True)

    async def btn_mult_base(self, interaction: discord.Interaction):
        modal = AddMultiplierModal(self.bot, 0, "Base Rate", "base", parent_view=self)
        await interaction.response.send_modal(modal)

    async def btn_mult_text(self, interaction: discord.Interaction):
        modal = AddMultiplierModal(self.bot, 0, "Text Messages", "text", parent_view=self)
        await interaction.response.send_modal(modal)

    async def btn_mult_voice(self, interaction: discord.Interaction):
        modal = AddMultiplierModal(self.bot, 0, "Voice Activity", "voice", parent_view=self)
        await interaction.response.send_modal(modal)

    async def btn_mult_chan(self, interaction: discord.Interaction):
        view = MultiplierChannelSelectView(self.bot, self.guild, parent_view=self)
        await interaction.response.send_message(view=view, ephemeral=True)

    async def btn_mult_role(self, interaction: discord.Interaction):
        view = MultiplierRoleSelectView(self.bot, self.guild, parent_view=self)
        await interaction.response.send_message(view=view, ephemeral=True)


class Activity(commands.GroupCog, name="activity", description="Dexel Activity Tracking & Leaderboard Commands"):
    """Full-fledged Activity Tracking & Role Management System for Dexel."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.last_message: Dict[Tuple[int, int], datetime] = {}

        # Database flush buffers
        self.raw_records_buffer: List[Tuple[int, int, Optional[int], str, datetime]] = []
        self.hourly_counts_buffer: Counter = Counter()
        self.daily_counts_buffer: Counter = Counter()
        self.monthly_counts_buffer: Counter = Counter()

        self.user_vc_task.start()
        self.db_flush_task.start()
        self.hourly_role_audit_task.start()

    def cog_unload(self) -> None:
        self.user_vc_task.cancel()
        self.db_flush_task.cancel()
        self.hourly_role_audit_task.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self.bot.db_manager:
            await activity_cache.load_from_db(self.bot.db_manager)

    # --- DM Notification Helpers ---
    async def send_dm_notification(self, member: discord.Member, view: discord.ui.View) -> None:
        if not self.bot.db_manager:
            return
        enabled = await self.bot.db_manager.get_user_notification_setting(member.id)
        if enabled:
            try:
                await member.send(view=view)
            except Exception:
                pass  # User DMs closed or blocked

    # --- Role Evaluation Engine ---
    async def evaluate_member_roles(self, member: discord.Member) -> None:
        """Evaluate and manage activity role tiers for a member."""
        if member.bot or not member.guild or not member.guild.me.guild_permissions.manage_roles:
            return

        guild = member.guild
        guild_id = guild.id
        settings = activity_cache.get_settings(guild_id)
        role_tiers_dict = activity_cache.role_tiers.get(guild_id, {})
        if not role_tiers_dict:
            return

        window_days = settings.get("activity_window_days", 7)
        remove_old_roles = settings.get("remove_old_roles", False)

        user_points = activity_cache.get_user_total_points(guild_id, member.id, window_days)
        sorted_tiers = sorted(role_tiers_dict.items(), key=lambda x: x[1], reverse=True)

        added_top_role = False
        bot_top_role = guild.me.top_role

        for role_id, threshold in sorted_tiers:
            role = guild.get_role(role_id)
            if not role or bot_top_role.position <= role.position:
                continue

            if user_points >= threshold:
                if not added_top_role or not remove_old_roles:
                    if role not in member.roles:
                        try:
                            await member.add_roles(role, reason="Dexel Activity Tier Gained")
                            logger.info(f"Assigned activity role {role.name} to {member} in {guild.name}")

                            # DM Celebration Notification
                            dm_view = create_v2_card_view(
                                title=f"Activity Tier Unlocked in {guild.name}!",
                                description=(
                                    f"Congratulations! You reached **{user_points:,.0f} activity points** in "
                                    f"**{guild.name}** over the last {window_days} days and unlocked the **{role.name}** role!"
                                ),
                                accent_color=COLOR_DEFAULT,
                            )
                            await self.send_dm_notification(member, dm_view)

                        except Exception as e:
                            logger.warning(f"Failed to add role {role.id} to {member.id}: {e}")
                    added_top_role = True
                elif remove_old_roles:
                    if role in member.roles:
                        try:
                            await member.remove_roles(role, reason="Dexel Activity Tier Replaced")
                            logger.info(f"Removed lower activity role {role.name} from {member} in {guild.name}")
                            added_top_role = True
                        except Exception as e:
                            logger.warning(f"Failed to remove role {role.id} from {member.id}: {e}")
            elif user_points < threshold and role in member.roles:
                try:
                    await member.remove_roles(role, reason="Dexel Activity Point Threshold Lost")
                    logger.info(f"Stripped activity role {role.name} from {member} in {guild.name}")

                    # DM Demotion Notification
                    dm_view = create_v2_card_view(
                        title=f"Activity Tier Update from {guild.name}",
                        description=(
                            f"Your **{role.name}** role in **{guild.name}** was removed because your activity "
                            f"dropped to **{user_points:,.0f} points** (required: {threshold:,} points) over the last {window_days} days."
                        ),
                        accent_color=COLOR_DEFAULT,
                    )
                    await self.send_dm_notification(member, dm_view)

                except Exception as e:
                    logger.warning(f"Failed to remove role {role.id} from {member.id}: {e}")

    # --- Message Tracking Event ---
    @commands.Cog.listener("on_message")
    async def on_activity_message(self, message: discord.Message) -> None:
        if not message.guild or not isinstance(message.author, discord.Member) or message.author.bot:
            return

        guild_id = message.guild.id
        author = message.author
        channel_id = message.channel.id

        blacklists = activity_cache.blacklists[guild_id]
        if channel_id in blacklists["channels"]:
            return

        author_role_ids = set(r.id for r in author.roles)
        if author_role_ids.intersection(blacklists["text_roles"]):
            return

        now = discord.utils.utcnow().replace(tzinfo=None)
        key = (guild_id, author.id)
        last_time = self.last_message.get(key)

        if last_time and (now - last_time) < timedelta(minutes=1):
            return

        self.last_message[key] = now

        # Calculate effective multiplier (base * text/voice * role * channel)
        mult = activity_cache.get_effective_multiplier(guild_id, channel_id, author, source="text")
        awarded_pts = 1.0 * mult

        # Add to memory cache
        activity_cache.add_point(guild_id, author.id, "message", now, points=awarded_pts)

        # Buffer for DB flush
        self.raw_records_buffer.append((author.id, guild_id, channel_id, "message", now))

        hour_dt = now.replace(minute=0, second=0, microsecond=0)
        day_date = now.date()
        month_date = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).date()

        b_key = (guild_id, author.id, "message")
        self.hourly_counts_buffer[(*b_key, hour_dt)] += awarded_pts
        self.daily_counts_buffer[(*b_key, day_date)] += awarded_pts
        self.monthly_counts_buffer[(*b_key, month_date)] += awarded_pts

        # Evaluate role tier
        await self.evaluate_member_roles(author)

    # --- Voice Tracking Task (Every 60 Seconds) ---
    @tasks.loop(minutes=1)
    async def user_vc_task(self) -> None:
        now = discord.utils.utcnow().replace(tzinfo=None)

        for guild in self.bot.guilds:
            guild_id = guild.id
            blacklists = activity_cache.blacklists[guild_id]

            for vc in guild.voice_channels:
                if vc.id in blacklists["channels"] or vc == guild.afk_channel:
                    continue

                non_bot_members = [m for m in vc.members if not m.bot]
                if len(non_bot_members) < 2:
                    continue  # Require at least 2 non-bot members in VC to count activity

                for member in non_bot_members:
                    voice_state = member.voice
                    if not voice_state or any([
                        voice_state.deaf, voice_state.mute,
                        voice_state.self_deaf, voice_state.self_mute,
                        voice_state.afk
                    ]):
                        continue

                    if set(r.id for r in member.roles).intersection(blacklists["vc_roles"]):
                        continue

                    # Calculate effective multiplier (base * text/voice * role * channel)
                    mult = activity_cache.get_effective_multiplier(guild_id, vc.id, member, source="voice")
                    awarded_pts = 1.0 * mult

                    # Award voice points per minute
                    activity_cache.add_point(guild_id, member.id, "voice", now, points=awarded_pts)
                    self.raw_records_buffer.append((member.id, guild_id, vc.id, "voice", now))

                    hour_dt = now.replace(minute=0, second=0, microsecond=0)
                    day_date = now.date()
                    month_date = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).date()

                    b_key = (guild_id, member.id, "voice")
                    self.hourly_counts_buffer[(*b_key, hour_dt)] += awarded_pts
                    self.daily_counts_buffer[(*b_key, day_date)] += awarded_pts
                    self.monthly_counts_buffer[(*b_key, month_date)] += awarded_pts

                    await self.evaluate_member_roles(member)

    @user_vc_task.before_loop
    async def before_user_vc_task(self) -> None:
        await self.bot.wait_until_ready()

    # --- DB Batch Flush Task (Every 60 Seconds) ---
    @tasks.loop(minutes=1)
    async def db_flush_task(self) -> None:
        if not self.bot.db_manager:
            return

        if not self.raw_records_buffer and not self.hourly_counts_buffer:
            return

        raw_snapshot = self.raw_records_buffer.copy()
        self.raw_records_buffer.clear()

        hourly_snapshot = list(self.hourly_counts_buffer.items())
        self.hourly_counts_buffer.clear()

        daily_snapshot = list(self.daily_counts_buffer.items())
        self.daily_counts_buffer.clear()

        monthly_snapshot = list(self.monthly_counts_buffer.items())
        self.monthly_counts_buffer.clear()

        hourly_records = [(g, u, src, hr, pts) for (g, u, src, hr), pts in hourly_snapshot]
        daily_records = [(g, u, src, dy, pts) for (g, u, src, dy), pts in daily_snapshot]
        monthly_records = [(g, u, src, mn, pts) for (g, u, src, mn), pts in monthly_snapshot]

        try:
            await self.bot.db_manager.flush_activity_data(
                raw_snapshot, hourly_records, daily_records, monthly_records
            )
            logger.info(f"Flushed {len(raw_snapshot)} raw activity events to database.")
        except Exception as e:
            logger.error(f"Failed to flush activity records to database: {e}")

    @db_flush_task.before_loop
    async def before_db_flush_task(self) -> None:
        await self.bot.wait_until_ready()

    # --- Hourly Audit Task ---
    @tasks.loop(hours=1)
    async def hourly_role_audit_task(self) -> None:
        logger.info("Executing hourly activity role audit sweep...")
        for guild in self.bot.guilds:
            role_tiers_dict = activity_cache.role_tiers.get(guild.id, {})
            if not role_tiers_dict:
                continue

            members_to_check = set()
            for role_id in role_tiers_dict.keys():
                role = guild.get_role(role_id)
                if role:
                    members_to_check.update(role.members)

            for member in members_to_check:
                await self.evaluate_member_roles(member)

    @hourly_role_audit_task.before_loop
    async def before_hourly_role_audit_task(self) -> None:
        await self.bot.wait_until_ready()

    # --- Slash Commands ---
    @app_commands.command(name="leaderboard", description="View the server activity leaderboard")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    @app_commands.describe(
        days="Timeframe in days (default: server window)",
        source="Filter activity source (Combined, Text Only, or Voice Only)"
    )
    @app_commands.choices(source=[
        app_commands.Choice(name="Combined Points", value="combined"),
        app_commands.Choice(name="Text Messages Only", value="text"),
        app_commands.Choice(name="Voice Activity Only", value="voice"),
    ])
    async def activity_leaderboard(
        self,
        interaction: discord.Interaction,
        days: Optional[int] = None,
        source: Optional[str] = "combined"
    ) -> None:
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        settings = activity_cache.get_settings(guild.id)
        window_days = days or settings.get("activity_window_days", 7)
        if window_days <= 0:
            window_days = 7

        await interaction.response.defer()

        src_mode = source or "combined"
        leaderboard_data = activity_cache.get_guild_leaderboard(guild.id, window_days, source=src_mode)
        formatted_lines = []

        caller_rank_str = "Unranked"
        caller_score = 0.0

        rank = 1
        for uid, bd, score in leaderboard_data:
            if uid == interaction.user.id:
                caller_rank_str = f"#{rank}"
                caller_score = score

            member = guild.get_member(uid)
            if not member:
                continue

            msgs = int(bd.get("message", 0))
            vc_mins = int(bd.get("voice", 0))
            vc_hours = vc_mins // 60
            rem_mins = vc_mins % 60
            vc_fmt = f"{vc_hours}h {rem_mins}m" if vc_hours > 0 else f"{rem_mins}m"

            badge = f"#{rank}"
            line = f"{badge}. **{member.mention}** — **{score:,.0f} pts** ({msgs:,} text, {vc_fmt} VC)"
            formatted_lines.append(line)
            rank += 1

        title_suffix = " (Text Only)" if src_mode == "text" else " (Voice Only)" if src_mode == "voice" else ""
        paginator = LeaderboardPaginator(
            items=formatted_lines,
            author_id=interaction.user.id,
            title=f"Activity Leaderboard ({window_days} Days){title_suffix}",
            caller_rank_str=caller_rank_str,
            caller_score=caller_score
        )
        await interaction.followup.send(view=paginator)

    @app_commands.command(name="roles", description="View configured activity role tiers and requirements")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def activity_roles(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        settings = activity_cache.get_settings(guild.id)
        window_days = settings.get("activity_window_days", 7)
        role_tiers = sorted(activity_cache.role_tiers.get(guild.id, {}).items(), key=lambda x: x[1], reverse=True)

        if not role_tiers:
            view = create_v2_card_view(
                title="Activity Role Tiers",
                description=(
                    "No activity role tiers have been set up for this server yet.\n"
                    "Admins can set up tiers using `/activity config`."
                ),
                accent_color=COLOR_DEFAULT,
            )
            await interaction.response.send_message(view=view)
            return

        fields = []
        for role_id, req in role_tiers:
            role = guild.get_role(role_id)
            if role:
                member_count = len(role.members)
                fields.append((
                    role.name,
                    f"{EMOJI_REPLYCONT} Role: {role.mention}\n{EMOJI_REPLYCONT} Required: **{req:,} pts**\n{EMOJI_REPLY} Current Members: **{member_count:,}**",
                    False
                ))

        view = create_v2_card_view(
            title=f"Activity Role Tiers — {guild.name}",
            description=f"Activity is calculated over a rolling window of **{window_days} days**.",
            fields=fields,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.response.send_message(view=view)

    @app_commands.command(name="graph", description="Generate a visual graph of user activity over time")
    @command_cooldown(1, 5.0)
    @require_bot_in_guild()
    @app_commands.describe(
        user="User to graph (default: yourself)",
        compare_with="Optional second user to compare activity against",
        days="Window in days (default: server window)"
    )
    async def activity_graph(
        self,
        interaction: discord.Interaction,
        user: Optional[discord.Member] = None,
        compare_with: Optional[discord.Member] = None,
        days: Optional[int] = None
    ) -> None:
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        target = user or interaction.user
        if not isinstance(target, discord.Member):
            target = guild.get_member(target.id) or target

        comp_target: Optional[discord.Member] = None
        if compare_with:
            comp_target = compare_with if isinstance(compare_with, discord.Member) else guild.get_member(compare_with.id)

        settings = activity_cache.get_settings(guild.id)
        window_days = days or settings.get("activity_window_days", 7)
        if window_days < 2:
            window_days = 2
        if window_days > 365:
            window_days = 365

        await interaction.response.defer()

        # Cerberus-identical rolling window calculation
        guild_window = settings.get("activity_window_days", 7)
        today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)

        if window_days <= 15:
            bucket_type = "hour"
        elif window_days > 365 * 2:
            bucket_type = "month"
        else:
            bucket_type = "day"

        def compute_rolling(target_m: discord.Member) -> List[float]:
            bucketed = activity_cache.get_bucketed_points(guild.id, target_m.id, bucket_type)
            if bucket_type == "month":
                graph_start = today - timedelta(days=window_days - 1)
                current_month = graph_start.replace(day=1)
                end_month = today.replace(day=1)
                m_points = []
                bucket = current_month
                while bucket <= end_month:
                    counter = bucketed.get(bucket.date() if isinstance(bucket, datetime) else bucket)
                    pts = (counter.get("message", 0) * point_weight("message")) + (counter.get("voice", 0) * point_weight("voice")) if counter else 0.0
                    m_points.append(pts)
                    if bucket.month == 12:
                        bucket = bucket.replace(year=bucket.year + 1, month=1)
                    else:
                        bucket = bucket.replace(month=bucket.month + 1)
                return m_points
            else:
                if bucket_type == "hour":
                    step_count = window_days * 24
                    rolling_window_size = guild_window * 24
                    graph_start_bucket = datetime.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=step_count - 1)
                    history_start = graph_start_bucket - timedelta(hours=rolling_window_size)
                    step_delta = timedelta(hours=1)
                else:
                    step_count = window_days
                    rolling_window_size = guild_window
                    graph_start = today - timedelta(days=window_days - 1)
                    graph_start_bucket = graph_start.replace(hour=0, minute=0, second=0, microsecond=0)
                    history_start = graph_start_bucket - timedelta(days=rolling_window_size)
                    step_delta = timedelta(days=1)

                raw_points = []
                for offset in range(step_count + rolling_window_size):
                    bucket_dt = history_start + (step_delta * offset)
                    bucket_key = bucket_dt.replace(minute=0, second=0, microsecond=0) if bucket_type == "hour" else bucket_dt.date()
                    counter = bucketed.get(bucket_key)
                    pts = (counter.get("message", 0) * point_weight("message")) + (counter.get("voice", 0) * point_weight("voice")) if counter else 0.0
                    raw_points.append(pts)

                r_points = []
                r_total = 0.0
                for idx, p in enumerate(raw_points):
                    r_total += p
                    if idx >= rolling_window_size:
                        r_total -= raw_points[idx - rolling_window_size]
                    if idx >= rolling_window_size:
                        r_points.append(r_total)
                return r_points[:step_count]

        target_rolling = compute_rolling(target)
        comp_rolling = compute_rolling(comp_target) if comp_target else []

        all_points = target_rolling + comp_rolling
        if not all_points or sum(all_points) == 0:
            view = create_v2_card_view(
                title="Activity Graph",
                description="They've not sent any messages or joined voice channels that I can graph.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.followup.send(view=view)
            return

        # Cerberus Matplotlib Graph Rendering Logic
        role_tiers = sorted(activity_cache.role_tiers.get(guild.id, {}).items(), key=lambda x: x[1])
        role_object_data = [
            (req, guild.get_role(r_id))
            for r_id, req in role_tiers
            if guild.get_role(r_id)
        ]

        fig: plt.Figure = plt.figure()
        ax: plt.Axes = fig.subplots()

        # Plot line for target user
        x_values = list(range(len(target_rolling)))
        ax.plot(
            x_values,
            target_rolling,
            'k-',
            label=target.display_name,
            color=(0.0, 0.0, 0.0)  # Black line
        )

        # Plot line for compare user if provided
        if comp_target and comp_rolling:
            x_values_comp = list(range(len(comp_rolling)))
            ax.plot(
                x_values_comp,
                comp_rolling,
                'k--',
                label=comp_target.display_name,
                color=(0.2, 0.2, 0.8)  # Blue dashed line
            )
            fig.legend(loc="upper left")

        MINOR_AXIS_STOP = 50
        max_points = max(all_points)

        if role_object_data:
            graph_height = max([
                role_object_data[-1][0] + MINOR_AXIS_STOP,
                math.ceil((max_points + 1) / MINOR_AXIS_STOP) * MINOR_AXIS_STOP
            ])
        else:
            graph_height = math.ceil((max_points + 1) / MINOR_AXIS_STOP) * MINOR_AXIS_STOP

        max_x = max(len(target_rolling), len(comp_rolling) if comp_rolling else 0)
        ax.axis([0, max_x, 0, graph_height])
        ax.axis('off')
        ax.grid(True)

        # Draw Cerberus filled colored horizontal tier bands (axhspan)
        for zorder, tier in zip(
            range(-100, -100 + (len(role_object_data) * 2), 2),
            role_object_data
        ):
            tier_req = tier[0]
            tier_role = tier[1]
            role_hex = f"{tier_role.color.value or 0xffffff:0>6X}" if (tier_role and getattr(tier_role, "color", None) is not None) else "FFFFFF"
            rgb = tuple(int(role_hex[x:x+2], 16) / 255 for x in (0, 2, 4))

            ax.axhspan(
                tier_req,
                graph_height,
                facecolor=rgb,
                zorder=zorder,
            )
            ax.axhspan(
                tier_req,
                tier_req + 1,
                facecolor="#000000",
                zorder=zorder + 1,
            )

        fig.tight_layout()

        buf = io.BytesIO()
        fig.savefig(
            buf,
            bbox_inches='tight',
            pad_inches=0,
            format='png',
        )
        buf.seek(0)
        plt.close(fig)

        file = discord.File(buf, filename="activity.png")

        if comp_target:
            msg = (
                f"Activity comparison graph between <@{target.id}> and <@{comp_target.id}> in a {window_days} day window, "
                f"showing average activity over each {guild_window} day period."
            )
        else:
            msg = (
                f"<@{target.id}>'s graph in a {window_days} day window, "
                f"showing average activity over each {guild_window} day period."
            )

        view = create_v2_card_view(
            title="📈 Activity Progression Graph",
            description=msg,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(file=file, view=view)

    # --- Comprehensive Interactive Config Dashboard ---
    @app_commands.command(name="config", description="Interactive control panel for activity tracking & role tiers")
    @command_cooldown(1, 3.0)
    @app_commands.checks.has_permissions(manage_guild=True)
    @require_bot_in_guild()
    async def activity_config(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        view = ActivityConfigDashboardView(self.bot, interaction.user.id, guild)
        await interaction.response.send_message(view=view)
        try:
            view.message = await interaction.original_response()
        except Exception:
            pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Activity(bot))
