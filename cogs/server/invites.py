import asyncio
import io
import logging
import math
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, Tuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.decorators import require_bot_in_guild
from utils.image_generator import ImageGenerator, LeaderboardEntry
from utils.rate_limiter import command_cooldown
from utils.invite_graph import parse_graph_duration, generate_server_members_graph, generate_user_invites_graph
from utils.invite_tracker import InviteTracker
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_card,
    create_v2_card_view,
    create_v2_card_container,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)

logger = logging.getLogger("dexel.invites")


# --- View User Invite Codes Popup Button & View ---
class UserInviteGraphView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, target_user: discord.Member) -> None:
        super().__init__(timeout=600.0)
        self.bot = bot
        self.guild = guild
        self.target_user = target_user
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        row = discord.ui.ActionRow()
        btn = discord.ui.Button(label="View Invite Codes", style=discord.ButtonStyle.secondary, emoji="🔗")
        btn.callback = self.btn_user_codes
        row.add_item(btn)
        container.add_item(row)
        self.add_item(container)

    async def btn_user_codes(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)

        db = getattr(self.bot, "db_manager", None)
        codes_data = await db.get_user_invite_codes_summary(self.guild.id, self.target_user.id) if db else []

        active_invites = {}
        if self.guild.me and self.guild.me.guild_permissions.manage_guild:
            try:
                inv_list = await self.guild.invites()
                for inv in inv_list:
                    if inv.inviter and inv.inviter.id == self.target_user.id:
                        active_invites[inv.code] = inv
            except Exception:
                pass

        if not codes_data and not active_invites:
            desc = f"No active or recorded invite codes found for {self.target_user.mention}."
        else:
            lines: List[str] = []
            seen_codes = set()

            for row in codes_data:
                code = row["code"]
                seen_codes.add(code)
                uses = row["uses"]
                leaves = row["leaves"]
                fakes = row["fakes"]
                net = uses - leaves - fakes

                active_inv = active_invites.get(code)
                chan_str = f" in <#{active_inv.channel.id}>" if (active_inv and active_inv.channel) else ""
                status_tag = "Active" if active_inv else "Past / Single-Use"

                lines.append(
                    f"{EMOJI_REPLYCONT} **`https://discord.gg/{code}`**{chan_str}\n"
                    f"{EMOJI_REPLY} `{status_tag}` ➜ **{net:+}** net `({uses} joins, {leaves} left, {fakes} fake)`"
                )

            for code, inv in active_invites.items():
                if code not in seen_codes:
                    chan_str = f" in <#{inv.channel.id}>" if inv.channel else ""
                    lines.append(
                        f"{EMOJI_REPLYCONT} **`https://discord.gg/{code}`**{chan_str}\n"
                        f"{EMOJI_REPLY} `Active` ➜ **+0** net `(0 joins)`"
                    )

            desc = "\n\n".join(lines[:15])
            if len(lines) > 15:
                desc += f"\n\n*... and {len(lines) - 15} more codes*"

        view = create_v2_card_view(
            title=f"Invite Codes — {self.target_user.display_name}",
            description=desc,
            thumbnail_url=self.target_user.display_avatar.url,
            footer=f"Server: {self.guild.name}",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view, ephemeral=True)


# --- Server Active Invites Button & View ---
class ServerInviteGraphView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, guild: discord.Guild) -> None:
        super().__init__(timeout=600.0)
        self.bot = bot
        self.guild = guild
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        row = discord.ui.ActionRow()
        btn = discord.ui.Button(label="Active Server Invites", style=discord.ButtonStyle.secondary, emoji="🔗")
        btn.callback = self.btn_server_codes
        row.add_item(btn)
        container.add_item(row)
        self.add_item(container)

    async def btn_server_codes(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)

        if not self.guild.me or not self.guild.me.guild_permissions.manage_guild:
            await interaction.followup.send("Bot requires **Manage Server** permission to inspect active invite links.", ephemeral=True)
            return

        try:
            invites = await self.guild.invites()
        except Exception as e:
            await interaction.followup.send(f"Failed to fetch invite links: {e}", ephemeral=True)
            return

        if not invites:
            desc = "No active invite links currently found in this server."
        else:
            sorted_invs = sorted(invites, key=lambda i: (i.uses or 0), reverse=True)
            lines = []
            for inv in sorted_invs[:12]:
                creator = inv.inviter.mention if inv.inviter else "@Unknown"
                chan = f"<#{inv.channel.id}>" if inv.channel else "#unknown"
                max_u = f" / {inv.max_uses}" if inv.max_uses else ""
                lines.append(
                    f"{EMOJI_REPLYCONT} **`https://discord.gg/{inv.code}`** ({chan})\n"
                    f"{EMOJI_REPLY} Created by {creator} ➜ **{inv.uses or 0}{max_u}** uses"
                )
            desc = "\n\n".join(lines)
            if len(sorted_invs) > 12:
                desc += f"\n\n*... and {len(sorted_invs) - 12} more active links*"

        view = create_v2_card_view(
            title=f"Active Server Invites — {self.guild.name}",
            description=desc,
            footer=f"Server: {self.guild.name} • {len(invites)} total active invites",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view, ephemeral=True)


# --- Top Recruiters Paginator View ---
class TopRecruitersPaginator(ModernV2LayoutView):
    """Interactive Components V2 view for browsing server recruiter rankings with image cards."""

    def __init__(
        self,
        bot: commands.Bot,
        guild_id: int,
        author_id: int,
        duration: Optional[str] = "all",
        page: int = 1,
        per_page: int = 10,
    ) -> None:
        super().__init__(timeout=600.0)
        self.bot = bot
        self.guild_id = guild_id
        self.author_id = author_id
        self.duration = duration or "all"
        self.page = max(1, page)
        self.per_page = per_page
        self.total_recruiters = 0
        self.vanity_count = 0
        self.max_page = 1
        self.image_gen = ImageGenerator()
        self._update_timeframe(self.duration)

    def _update_timeframe(self, dur: str) -> None:
        self.duration = dur
        self.since_dt, self.duration_label, _ = parse_graph_duration(dur)

    def build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Image Card MediaGallery
        container.add_item(
            discord.ui.MediaGallery(
                discord.MediaGalleryItem("attachment://invite_leaderboard.png")
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        # Dropdown Timeframe Filter
        time_row = discord.ui.ActionRow()
        time_select = discord.ui.Select(
            placeholder="Filter Timeframe...",
            options=[
                discord.SelectOption(label="All-Time", value="all", description="All-time recruiter rankings", emoji="♾️", default=(self.duration == "all")),
                discord.SelectOption(label="Past 7 Days", value="7d", description="Recruiter rankings over the last 7 days", emoji="📅", default=(self.duration == "7d")),
                discord.SelectOption(label="Past 14 Days", value="14d", description="Recruiter rankings over the last 14 days", emoji="📅", default=(self.duration == "14d")),
                discord.SelectOption(label="Past 30 Days", value="30d", description="Recruiter rankings over the last 30 days", emoji="🗓️", default=(self.duration == "30d")),
            ],
            custom_id="invite_lb_time",
        )
        time_select.callback = self._on_time_change
        time_row.add_item(time_select)
        container.add_item(time_row)
        container.add_item(discord.ui.Separator(visible=True))

        # Nav Row
        nav_row = discord.ui.ActionRow()
        prev_btn = discord.ui.Button(label="◀", style=discord.ButtonStyle.secondary, disabled=(self.page <= 1), custom_id="inv_lb_prev")
        prev_btn.callback = self._on_prev
        nav_row.add_item(prev_btn)

        page_btn = discord.ui.Button(label=f"Page {self.page} / {self.max_page}", style=discord.ButtonStyle.secondary, disabled=True, custom_id="inv_lb_count")
        nav_row.add_item(page_btn)

        next_btn = discord.ui.Button(label="▶", style=discord.ButtonStyle.secondary, disabled=(self.page >= self.max_page), custom_id="inv_lb_next")
        next_btn.callback = self._on_next
        nav_row.add_item(next_btn)

        container.add_item(nav_row)
        self.add_item(container)

    async def render_current_page(self) -> io.BytesIO:
        db = getattr(self.bot, "db_manager", None)
        if not db:
            return io.BytesIO()

        self.total_recruiters = await db.get_total_recruiters_count(self.guild_id, since_dt=self.since_dt)
        self.vanity_count = await db.get_guild_vanity_join_count(self.guild_id, since_dt=self.since_dt)
        self.max_page = max(1, math.ceil(self.total_recruiters / self.per_page))
        self.page = min(self.page, self.max_page)

        offset = (self.page - 1) * self.per_page
        records = await db.get_invite_leaderboard(
            self.guild_id,
            limit=self.per_page,
            offset=offset,
            since_dt=self.since_dt,
        )

        guild = self.bot.get_guild(self.guild_id)
        guild_name = guild.name if guild else "Server"

        caller_rank, _ = await db.get_user_invite_rank(self.guild_id, self.author_id)
        caller_stats = await db.get_user_invites(self.guild_id, self.author_id)
        caller_net = caller_stats.get("net", 0)
        caller_str = f"Your Position: #{caller_rank} • {caller_net:+} net invites" if caller_rank > 0 else "Your Position: Unranked"

        max_net = max(1, records[0]["net"]) if records and records[0]["net"] > 0 else 1

        async def fetch_avatar_and_name(uid: int) -> Tuple[Optional[bytes], str]:
            member = guild.get_member(uid) if guild else None
            user = member or self.bot.get_user(uid)
            if not user:
                try:
                    user = await self.bot.fetch_user(uid)
                except Exception:
                    user = None
            name = user.display_name if user else f"User {uid}"
            av_bytes = None
            if user:
                try:
                    av_bytes = await asyncio.wait_for(user.display_avatar.with_format("png").with_size(64).read(), timeout=2.5)
                except Exception:
                    try:
                        av_bytes = await asyncio.wait_for(user.display_avatar.read(), timeout=2.0)
                    except Exception:
                        av_bytes = None
            return av_bytes, name

        user_info = await asyncio.gather(*[fetch_avatar_and_name(row["user_id"]) for row in records])

        entries: List[LeaderboardEntry] = []
        for idx, (row, (av_bytes, name)) in enumerate(zip(records, user_info), start=offset + 1):
            net = row["net"]
            reg = row["regular"]
            left = row["leaves"]
            fake = row["fakes"]
            progress = min(1.0, max(0.0, net / max_net)) if max_net > 0 and net > 0 else 0.0

            entries.append(
                LeaderboardEntry(
                    rank=idx,
                    name=name,
                    avatar_bytes=av_bytes,
                    primary_metric=f"{net:+} net",
                    secondary_metric=f"{reg} reg • {left} left • {fake} fake",
                    progress=progress,
                    is_caller=(row["user_id"] == self.author_id),
                )
            )

        badge_text = f"{self.duration_label.upper()}"

        return await self.image_gen.generate_leaderboard_card(
            title=f"{guild_name}",
            subtitle=f"Recruiter Leaderboard • {self.duration_label}",
            entries=entries,
            badge_text=badge_text,
            caller_rank_text=caller_str,
            guild_name=guild_name,
            accent_color="#58A6FF",
        )

    async def _on_time_change(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("You cannot control this leaderboard view.", ephemeral=True)
            return
        values = interaction.data.get("values", [])
        if values and values[0] != self.duration:
            self._update_timeframe(values[0])
            self.page = 1
            await interaction.response.defer()
            buf = await self.render_current_page()
            self.build_layout()
            file = discord.File(buf, filename="invite_leaderboard.png")
            await interaction.edit_original_response(attachments=[file], view=self)
        else:
            await interaction.response.defer()

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("You cannot control this leaderboard view.", ephemeral=True)
            return
        if self.page > 1:
            self.page -= 1
            await interaction.response.defer()
            buf = await self.render_current_page()
            self.build_layout()
            file = discord.File(buf, filename="invite_leaderboard.png")
            await interaction.edit_original_response(attachments=[file], view=self)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("You cannot control this leaderboard view.", ephemeral=True)
            return
        if self.page < self.max_page:
            self.page += 1
            await interaction.response.defer()
            buf = await self.render_current_page()
            self.build_layout()
            file = discord.File(buf, filename="invite_leaderboard.png")
            await interaction.edit_original_response(attachments=[file], view=self)

    async def get_embed(self) -> None:
        """Legacy placeholder."""
        return None


# Alias for backward compatibility
InviteLeaderboardView = TopRecruitersPaginator


# --- Fake Threshold Modal ---
class SetFakeThresholdModal(discord.ui.Modal, title="Set Fake Account Threshold"):
    threshold_input = discord.ui.TextInput(
        label="Minimum Account Age in Days (0 - 30)",
        placeholder="e.g., 3",
        default="3",
        min_length=1,
        max_length=2,
        required=True,
    )

    def __init__(self, bot: commands.Bot, guild_id: int, parent_view: Any) -> None:
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            val = int(self.threshold_input.value.strip())
            if not (0 <= val <= 30):
                raise ValueError()
        except ValueError:
            await interaction.response.send_message("Please enter a valid integer between 0 and 30.", ephemeral=True)
            return

        await interaction.response.defer()

        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.update_invite_config(self.guild_id, fake_threshold_days=val)

        await self.parent_view.refresh(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.invites").error(f"Error in SetFakeThresholdModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while saving threshold. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while saving threshold. Please try again.", ephemeral=True)
        except Exception:
            pass


# --- Add Invite Role Modal ---
class AddInviteRoleModal(discord.ui.Modal, title="Add Invite Milestone Tier"):
    threshold_input = discord.ui.TextInput(
        label="Required Net Invites",
        placeholder="e.g., 5",
        min_length=1,
        max_length=4,
        required=True,
    )

    def __init__(self, bot: commands.Bot, role: discord.Role, parent_view: Any) -> None:
        super().__init__()
        self.bot = bot
        self.role = role
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            val = int(self.threshold_input.value.strip())
            if val <= 0:
                raise ValueError()
        except ValueError:
            await interaction.response.send_message("Please enter a positive integer.", ephemeral=True)
            return

        await interaction.response.defer()

        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_invite_role(self.role.guild.id, self.role.id, val)

            # Auto-sync: immediately award the role to any existing member who qualifies
            try:
                recruiters = await db.get_all_guild_recruiters(self.role.guild.id)
                inv_cog = self.bot.get_cog("invites")
                tracker = getattr(inv_cog, "tracker", None) if inv_cog else None
                if tracker:
                    for uid in recruiters:
                        asyncio.create_task(tracker.evaluate_invite_roles(self.role.guild, uid, db))
            except Exception:
                pass

        try:
            await interaction.followup.send(
                f"✅ Configured milestone: {self.role.mention} unlocked at **{val:,} net invites** (evaluated for existing members).",
                ephemeral=True,
            )
        except Exception:
            pass

        if hasattr(self.parent_view, "refresh"):
            await self.parent_view.refresh()

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.invites").error(f"Error in AddInviteRoleModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while saving invite milestone. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while saving invite milestone. Please try again.", ephemeral=True)
        except Exception:
            pass


# --- Add Invite Role View ---
class AddInviteRoleSelectView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, parent_view: Any) -> None:
        super().__init__(timeout=600.0)
        self.bot = bot
        self.parent_view = parent_view
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### ➕ Add Invite Milestone Tier\nSelect a role to assign to members reaching a net invite threshold."))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        role_select = discord.ui.RoleSelect(placeholder="Select a role for milestone tier...")
        role_select.callback = self._on_role_select
        row.add_item(role_select)
        container.add_item(row)
        self.add_item(container)

    async def _on_role_select(self, interaction: discord.Interaction) -> None:
        select = interaction.data.get("values", [])
        if not select:
            return
        role_id = int(select[0])
        role = interaction.guild.get_role(role_id) if interaction.guild else None
        if not role:
            await interaction.response.send_message("Could not resolve selected role.", ephemeral=True)
            return
        modal = AddInviteRoleModal(self.bot, role, self.parent_view)
        await interaction.response.send_modal(modal)


# --- Remove Invite Role View ---
class RemoveInviteRoleSelectView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, parent_view: Any, roles_data: List[Any]) -> None:
        super().__init__(timeout=600.0)
        self.bot = bot
        self.guild = guild
        self.parent_view = parent_view
        self.roles_data = roles_data
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### 🗑️ Remove Invite Role Milestone Tier\nSelect a milestone tier to remove from automatic assignment."))
        container.add_item(discord.ui.Separator(visible=True))

        options: List[discord.SelectOption] = []
        for row in self.roles_data:
            role_id = row["role_id"]
            req = row["threshold"]
            role = self.guild.get_role(role_id)
            label = role.name if role else f"Deleted Role ({role_id})"
            options.append(
                discord.SelectOption(
                    label=label[:100],
                    value=str(role_id),
                    description=f"Requires {req:,} net invites",
                )
            )

        if not options:
            options.append(discord.SelectOption(label="No invite roles configured", value="none", default=True))

        row = discord.ui.ActionRow()
        select_component = discord.ui.Select(
            placeholder="Select an invite role tier to remove...",
            options=options[:25],
            disabled=(options[0].value == "none"),
        )
        select_component.callback = self.on_remove_select
        row.add_item(select_component)
        container.add_item(row)
        self.add_item(container)

    async def on_remove_select(self, interaction: discord.Interaction) -> None:
        select = interaction.data.get("values", [])[0]
        if select == "none":
            return

        role_id = int(select)
        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.remove_invite_role(self.guild.id, role_id)

        role = self.guild.get_role(role_id)
        name = role.name if role else f"ID {role_id}"
        try:
            await interaction.response.send_message(f"🗑️ Removed invite role milestone tier for **{name}**.", ephemeral=True)
        except Exception:
            pass

        if hasattr(self.parent_view, "refresh"):
            await self.parent_view.refresh()


# --- Invite Roles Sub-Dashboard ---
class InviteRolesDashboardView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, parent_view: Any) -> None:
        super().__init__(timeout=600.0)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.parent_view = parent_view

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the administrator who opened this panel can interact with it.",
                ephemeral=True,
            )
            return False
        return True

    async def build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        db = getattr(self.bot, "db_manager", None)
        roles_tiers = await db.get_invite_roles(self.guild.id) if db else []

        header_text = (
            f"### 🏆 Invite Role Milestone Tiers — {self.guild.name}\n"
            "Members automatically receive roles upon reaching Net Invite thresholds."
        )
        container.add_item(discord.ui.TextDisplay(header_text))
        container.add_item(discord.ui.Separator(visible=True))

        if not roles_tiers:
            tiers_text = "*No invite role milestone tiers configured yet.*\nClick **Add Tier** below to create one."
        else:
            lines = []
            for i, row in enumerate(roles_tiers):
                role = self.guild.get_role(row["role_id"])
                req = row["threshold"]
                mention = role.mention if role else f"`[Deleted Role: {row['role_id']}]`"
                prefix = EMOJI_REPLY if i == len(roles_tiers) - 1 else EMOJI_REPLYCONT
                lines.append(f"{prefix} **{req:,} Net Invites** ➜ {mention}")
            tiers_text = "\n".join(lines)

        container.add_item(discord.ui.TextDisplay(f"**Active Milestones**\n{tiers_text}"))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        btn_add = discord.ui.Button(label="Add Tier", style=discord.ButtonStyle.primary, emoji="➕")
        btn_add.callback = self.btn_add_role
        row.add_item(btn_add)

        btn_rem = discord.ui.Button(label="Remove Tier", style=discord.ButtonStyle.danger, emoji="🗑️")
        btn_rem.callback = self.btn_remove_role
        row.add_item(btn_rem)

        btn_back = discord.ui.Button(label="Back to Config", style=discord.ButtonStyle.secondary, emoji="↩️")
        btn_back.callback = self.btn_back
        row.add_item(btn_back)

        container.add_item(row)
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Formula: Net Invites = Regular - Leaves - Fakes"))
        self.add_item(container)

    async def refresh(self, interaction: Optional[discord.Interaction] = None) -> None:
        await self.build_layout()
        if interaction:
            try:
                if not interaction.response.is_done():
                    await interaction.response.defer()
                await interaction.edit_original_response(view=self)
                return
            except Exception:
                pass

    async def btn_add_role(self, interaction: discord.Interaction) -> None:
        view = AddInviteRoleSelectView(self.bot, self)
        await interaction.response.send_message(view=view, ephemeral=True)

    async def btn_remove_role(self, interaction: discord.Interaction) -> None:
        db = getattr(self.bot, "db_manager", None)
        roles_tiers = await db.get_invite_roles(self.guild.id) if db else []
        view = RemoveInviteRoleSelectView(self.bot, self.guild, self, roles_tiers)
        await interaction.response.send_message(view=view, ephemeral=True)

    async def btn_back(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.parent_view.refresh(interaction)


# --- Main Invite Config Dashboard ---
class InviteConfigDashboardView(ModernV2LayoutView):
    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild) -> None:
        super().__init__(timeout=900.0)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the administrator who invoked `/invites config` can interact with this control panel.",
                ephemeral=True,
            )
            return False
        return True

    async def build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        db = getattr(self.bot, "db_manager", None)
        config_data = await db.get_invite_config(self.guild.id) if db else {"enabled": True, "fake_threshold_days": 3, "dont_count_rejoins": True}
        roles_data = await db.get_invite_roles(self.guild.id) if db else []

        enabled = config_data.get("enabled", True)
        fake_days = config_data.get("fake_threshold_days", 3)
        dont_rejoins = config_data.get("dont_count_rejoins", True)

        header_text = (
            f"### ⚙️ Invite Tracking Configuration — {self.guild.name}\n"
            "Manage server invite tracking, anti-fake criteria, rejoin rules, and role tiers."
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

        role_summary = f"**{len(roles_data)}** milestone tier(s) configured" if roles_data else "*None configured*"

        body_text = (
            f"{EMOJI_REPLYCONT} **Tracking Status**: `{'ENABLED' if enabled else 'DISABLED'}`\n"
            f"{EMOJI_REPLYCONT} **Fake Account Threshold**: `Account age < {fake_days}d`\n"
            f"{EMOJI_REPLYCONT} **Don't Count Rejoins**: `{'ENABLED (Counts as Fake)' if dont_rejoins else 'DISABLED (Counts as Regular)'}`\n"
            f"{EMOJI_REPLY} **Milestone Roles**: {role_summary}"
        )
        container.add_item(discord.ui.TextDisplay(body_text))
        container.add_item(discord.ui.Separator(visible=True))

        row0 = discord.ui.ActionRow()
        btn_toggle = discord.ui.Button(
            label=f"Tracking: {'ON' if enabled else 'OFF'}",
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.danger,
        )
        btn_toggle.callback = self.btn_toggle_tracking
        row0.add_item(btn_toggle)

        btn_fake = discord.ui.Button(label=f"Fake Age: {fake_days}d", style=discord.ButtonStyle.secondary, emoji="🛡️")
        btn_fake.callback = self.btn_fake_threshold
        row0.add_item(btn_fake)

        btn_rejoins = discord.ui.Button(
            label=f"Rejoins: {'Fake' if dont_rejoins else 'Count'}",
            style=discord.ButtonStyle.primary if dont_rejoins else discord.ButtonStyle.secondary,
        )
        btn_rejoins.callback = self.btn_toggle_rejoins
        row0.add_item(btn_rejoins)
        container.add_item(row0)

        row1 = discord.ui.ActionRow()
        btn_roles = discord.ui.Button(label="Manage Invite Roles", style=discord.ButtonStyle.primary, emoji="🏆")
        btn_roles.callback = self.btn_manage_roles
        row1.add_item(btn_roles)

        btn_refresh = discord.ui.Button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄")
        btn_refresh.callback = self.btn_refresh_all
        row1.add_item(btn_refresh)
        container.add_item(row1)

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Formula: Net Invites = Regular - Leaves - Fakes"))
        self.add_item(container)

    async def refresh(self, interaction: Optional[discord.Interaction] = None) -> None:
        await self.build_layout()
        if interaction:
            try:
                if not interaction.response.is_done():
                    await interaction.response.defer()
                await interaction.edit_original_response(view=self)
                return
            except Exception:
                pass

    async def btn_toggle_tracking(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db = getattr(self.bot, "db_manager", None)
        if db:
            cfg = await db.get_invite_config(self.guild.id)
            new_state = not cfg.get("enabled", True)
            await db.update_invite_config(self.guild.id, enabled=new_state)
        await self.refresh(interaction)

    async def btn_fake_threshold(self, interaction: discord.Interaction) -> None:
        modal = SetFakeThresholdModal(self.bot, self.guild.id, self)
        await interaction.response.send_modal(modal)

    async def btn_toggle_rejoins(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db = getattr(self.bot, "db_manager", None)
        if db:
            cfg = await db.get_invite_config(self.guild.id)
            new_rejoins = not cfg.get("dont_count_rejoins", True)
            await db.update_invite_config(self.guild.id, dont_count_rejoins=new_rejoins)
        await self.refresh(interaction)

    async def btn_manage_roles(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        roles_view = InviteRolesDashboardView(self.bot, self.author_id, self.guild, self)
        await roles_view.build_layout()
        await interaction.edit_original_response(view=roles_view)

    async def btn_refresh_all(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.refresh(interaction)


# --- Invites Cog ---
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
@app_commands.allowed_installs(guilds=True, users=False)
class Invites(commands.GroupCog, name="invites", description="Enterprise Invite Tracking & Visual Analytics"):
    """Modular Invite Tracking, Analytics Graphs, and Milestone Roles Cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.tracker: InviteTracker = getattr(bot, "invite_tracker", None) or InviteTracker()
        self.snapshot_task.start()
        self.hourly_invite_role_audit_task.start()

    def cog_unload(self) -> None:
        self.snapshot_task.cancel()
        self.hourly_invite_role_audit_task.cancel()

    async def _get_db(self) -> Any:
        if hasattr(self.bot, "get_db"):
            return await self.bot.get_db()
        return getattr(self.bot, "db_manager", None)

    # --- Listeners ---
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        db = await self._get_db()
        for guild in self.bot.guilds:
            await self.tracker.update_guild_cache(guild)
            if db:
                try:
                    await db.record_guild_member_count(guild.id, guild.member_count)
                except Exception:
                    pass

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self.tracker.update_guild_cache(guild)
        db = await self._get_db()
        if db:
            try:
                await db.record_guild_member_count(guild.id, guild.member_count)
            except Exception:
                pass

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite) -> None:
        if invite.guild and isinstance(invite.guild, discord.Guild):
            await self.tracker.update_guild_cache(invite.guild)

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite) -> None:
        if invite.guild and isinstance(invite.guild, discord.Guild):
            await self.tracker.update_guild_cache(invite.guild)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        db = await self._get_db()
        if not db:
            return
        await self.tracker.resolve_join(member, db)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        db = await self._get_db()
        if not db:
            return
        await self.tracker.resolve_leave(member, db)

    # --- Periodic 30-Minute Snapshot Task ---
    @tasks.loop(minutes=30)
    async def snapshot_task(self) -> None:
        db = await self._get_db()
        if not db:
            return
        for guild in self.bot.guilds:
            try:
                await db.record_guild_member_count(guild.id, guild.member_count)
            except Exception:
                pass

    @snapshot_task.before_loop
    async def before_snapshot_task(self) -> None:
        await self.bot.wait_until_ready()

    # --- Periodic 30-Minute Role Audit Sweep Task ---
    @tasks.loop(minutes=30)
    async def hourly_invite_role_audit_task(self) -> None:
        db = await self._get_db()
        if not db:
            return
        for guild in self.bot.guilds:
            try:
                roles_tiers = await db.get_invite_roles(guild.id)
                if not roles_tiers:
                    continue
                recruiters = await db.get_all_guild_recruiters(guild.id)
                for uid in recruiters:
                    await self.tracker.evaluate_invite_roles(guild, uid, db)
            except Exception as e:
                logger.debug(f"Invite role audit error in {guild.id}: {e}")

    @hourly_invite_role_audit_task.before_loop
    async def before_hourly_invite_role_audit_task(self) -> None:
        await self.bot.wait_until_ready()

    # --- Slash Commands ---
    @app_commands.command(name="view", description="View server member growth timeline or a member's invite metrics graph")
    @command_cooldown(1, 5.0)
    @require_bot_in_guild()
    @app_commands.describe(
        user="Optional member to graph invite metrics for (leave empty for server member timeline)",
        duration="Custom time span: '7d', '14d', '30d', '90d', '1w', '2w', '1mo', '1y', 'all' (default: 30d)",
    )
    async def view(
        self,
        interaction: discord.Interaction,
        user: Optional[discord.Member] = None,
        duration: Optional[str] = "30d",
    ) -> None:
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command must be run inside a server.", ephemeral=True)
            return

        db = await self._get_db()
        if not db:
            await interaction.response.send_message("Database service currently unavailable.", ephemeral=True)
            return

        await interaction.response.defer()

        since_dt, duration_label, _ = parse_graph_duration(duration)

        # CASE 1: No user specified -> Server Total Members Timeline Graph
        if user is None:
            history_records = await db.get_guild_member_count_history(guild.id, since_dt=since_dt)
            buf = await asyncio.to_thread(generate_server_members_graph, guild, history_records, since_dt, duration_label)
            file = discord.File(buf, filename="server_members.png")

            analytics = await db.get_guild_invite_analytics(guild.id, since_dt=since_dt)
            view = ServerInviteGraphView(self.bot, guild)
            embed = create_card(
                title=f"Server Member Growth — {guild.name}",
                fields=[
                    ("Current Members", f"**{guild.member_count:,}**", True),
                    ("New Joins", f"**+{analytics['total_joins']:,}**", True),
                    ("Departures", f"**-{analytics['total_leaves']:,}**", True),
                    ("Net Growth", f"**{analytics['net_growth']:+,}**", True),
                    ("Vanity Joins", f"**{analytics['vanity_joins']:,}**", True),
                    ("Active Recruiters", f"**{analytics['active_recruiters']:,}**", True),
                ],
                footer=f"Time Span: {duration_label}",
                image_url="attachment://server_members.png",
                color=COLOR_DEFAULT,
            )
            await interaction.followup.send(file=file, embed=embed, view=view)
            return

        # CASE 2: User specified -> User Invite Breakdown Graph
        target = user
        user_stats = await db.get_user_invites(guild.id, target.id)
        rank, total_recruiters = await db.get_user_invite_rank(guild.id, target.id)
        join_records = await db.get_user_invite_history(guild.id, target.id, since_dt=since_dt)

        buf = await asyncio.to_thread(generate_user_invites_graph, guild, target, join_records, since_dt, duration_label, user_stats)
        file = discord.File(buf, filename="user_invites.png")

        net = user_stats["net"]
        reg = user_stats["regular"]
        leaves = user_stats["leaves"]
        fakes = user_stats["fakes"]
        rank_str = f"#{rank} of {total_recruiters:,}" if rank > 0 else "Unranked"

        view = UserInviteGraphView(self.bot, guild, target)
        embed = create_card(
            title=f"Recruiter Stats — {target.display_name}",
            thumbnail_url=target.display_avatar.url,
            fields=[
                ("Net Invites", f"**{net:+}**", True),
                ("Regular Joins", f"**{reg:,}**", True),
                ("Leaves", f"**{leaves:,}**", True),
                ("Fake Accounts", f"**{fakes:,}**", True),
                ("Server Rank", f"**{rank_str}**", True),
            ],
            footer=f"Net = Regular ({reg}) - Leaves ({leaves}) - Fakes ({fakes}) • Span: {duration_label}",
            image_url="attachment://user_invites.png",
            color=COLOR_DEFAULT,
        )
        await interaction.followup.send(file=file, embed=embed, view=view)

    @app_commands.command(name="leaderboard", description="View server top recruiters leaderboard with optional time filtering")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    @app_commands.describe(
        duration="Optional time frame filter: '7d', '14d', '30d', '1w', '1mo', '1y', 'all' (default: all-time)",
        page="Page number to view (default: 1)",
    )
    async def leaderboard(
        self,
        interaction: discord.Interaction,
        duration: Optional[str] = "all",
        page: Optional[int] = 1,
    ) -> None:
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command must be run inside a server.", ephemeral=True)
            return

        db = await self._get_db()
        if not db:
            await interaction.response.send_message("Database service currently unavailable.", ephemeral=True)
            return

        await interaction.response.defer()

        paginator = InviteLeaderboardView(
            bot=self.bot,
            guild_id=guild.id,
            author_id=interaction.user.id,
            duration=duration or "all",
            page=page or 1,
        )
        buf = await paginator.render_current_page()
        paginator.build_layout()
        file = discord.File(buf, filename="invite_leaderboard.png")
        await interaction.followup.send(file=file, view=paginator)

    @app_commands.command(name="config", description="Configure invite tracking, anti-fake criteria, and milestone role tiers")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def config(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command must be run inside a server.", ephemeral=True)
            return

        # Permission check
        if isinstance(interaction.user, discord.Member) and not interaction.user.guild_permissions.manage_guild:
            view = create_v2_card_view(
                title="Missing Permissions",
                description="You need **Manage Server** permission to configure invite tracking.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        db = await self._get_db()
        if not db:
            await interaction.response.send_message("Database service currently unavailable.", ephemeral=True)
            return

        dashboard = InviteConfigDashboardView(self.bot, interaction.user.id, guild)
        await dashboard.build_layout()
        await interaction.response.send_message(view=dashboard)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Invites(bot))

