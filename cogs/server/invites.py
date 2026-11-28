import asyncio
import io
import logging
import math
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, Tuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.command_gate import CommandGate
from utils.decorators import require_bot_in_guild
from utils.permissions import check as perm_check
from utils.image_generator import ImageGenerator, LeaderboardEntry
from utils.rate_limiter import command_cooldown
from utils.invite_graph import parse_graph_duration, generate_server_members_graph, generate_user_invites_graph
from utils.invite_tracker import InviteTracker
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_card,
    create_v2_card_view,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)
from utils.modules.panel import send_result
from utils.icons import icon
from utils.members import resolve_member

logger = logging.getLogger("dexel.invites")


# --- View User Invite Codes Popup Button & View ---
class UserInviteGraphView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, target_user: discord.Member) -> None:
        super().__init__(timeout=600.0)
        self.bot = bot
        self.guild = guild
        self.target_user = target_user
        self.message: Optional[discord.Message] = None
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        btn = discord.ui.Button(label="View Invite Codes", style=discord.ButtonStyle.secondary, emoji=icon("link"))
        btn.callback = self.btn_user_codes
        self.add_item(btn)

    async def on_timeout(self) -> None:
        try:
            for item in self.children:
                item.disabled = True
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass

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
                code_url = f"**`https://discord.gg/{code}`**" if code not in ("Unknown", "Single-Use") else f"**`[{code}]`**"

                lines.append(
                    f"{EMOJI_REPLYCONT} {code_url}{chan_str}\n"
                    f"{EMOJI_REPLY} `{status_tag}` ➜ **{net:+}** net `({uses} joins, {leaves} left, {fakes} fake)`"
                )

            for code, inv in active_invites.items():
                if code not in seen_codes:
                    chan_str = f" in <#{inv.channel.id}>" if inv.channel else ""
                    code_url = f"**`https://discord.gg/{code}`**" if code not in ("Unknown", "Single-Use") else f"**`[{code}]`**"
                    lines.append(
                        f"{EMOJI_REPLYCONT} {code_url}{chan_str}\n"
                        f"{EMOJI_REPLY} `Active` ➜ **+0** net `(0 joins)`"
                    )

            desc = "\n\n".join(lines[:15])
            if len(lines) > 15:
                desc += f"\n\n*... and {len(lines) - 15} more codes*"

        view = create_v2_card_view(
            title=f"Invite Codes: {self.target_user.display_name}",
            description=desc,
            thumbnail_url=self.target_user.display_avatar.url,
            footer=f"Server: {self.guild.name}",
        )
        await interaction.followup.send(view=view, ephemeral=True)


# --- Server Active Invites Button & View ---
class ServerInviteGraphView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild) -> None:
        super().__init__(timeout=600.0)
        self.bot = bot
        self.guild = guild
        self.message: Optional[discord.Message] = None
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        btn = discord.ui.Button(label="Active Server Invites", style=discord.ButtonStyle.secondary, emoji=icon("link"))
        btn.callback = self.btn_server_codes
        self.add_item(btn)

    async def on_timeout(self) -> None:
        try:
            for item in self.children:
                item.disabled = True
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass

    async def btn_server_codes(self, interaction: discord.Interaction) -> None:
        # Every invite code with its channel and creator is Manage Server information in Discord too.
        if not perm_check(interaction.user, "invites", "components", "server_codes")[0]:
            await interaction.response.send_message("You need **Manage Server** to see the server's invite codes.", ephemeral=True)
            return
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
            title="Active Server Invites",
            description=desc,
            footer=f"Server: {self.guild.name} • {len(invites)} total active invites",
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
        container = discord.ui.Container()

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
        prev_btn = discord.ui.Button(emoji=icon("prev"), style=discord.ButtonStyle.secondary, disabled=(self.page <= 1), custom_id="inv_lb_prev")
        prev_btn.callback = self._on_prev
        nav_row.add_item(prev_btn)

        page_btn = discord.ui.Button(label=f"Page {self.page} / {self.max_page}", emoji=icon("list"), style=discord.ButtonStyle.secondary, disabled=True, custom_id="inv_lb_count")
        nav_row.add_item(page_btn)

        next_btn = discord.ui.Button(emoji=icon("forward"), style=discord.ButtonStyle.secondary, disabled=(self.page >= self.max_page), custom_id="inv_lb_next")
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

        caller_rank, _ = await db.get_user_invite_rank(self.guild_id, self.author_id, since_dt=self.since_dt)
        if self.since_dt:
            caller_history = await db.get_user_invite_history(self.guild_id, self.author_id, since_dt=self.since_dt)
            reg_c = len(caller_history)
            leaves_c = sum(1 for r in caller_history if r["is_left"] and not r["is_fake"])
            fakes_c = sum(1 for r in caller_history if r["is_fake"])
            caller_net = reg_c - leaves_c - fakes_c
        else:
            caller_stats = await db.get_user_invites(self.guild_id, self.author_id)
            caller_net = caller_stats.get("net", 0)
        caller_str = f"Your Position: #{caller_rank} • {caller_net:+} net invites" if caller_rank > 0 else "Your Position: Unranked"

        max_net = max(1, records[0]["net"]) if records and records[0]["net"] > 0 else 1

        async def fetch_avatar_and_name(uid: int) -> Tuple[Optional[bytes], str]:
            member = None
            if guild:
                try:
                    member = await asyncio.wait_for(resolve_member(guild, uid), timeout=2.0)
                except Exception:
                    member = None
            user = member or self.bot.get_user(uid)
            if not user:
                try:
                    user = await asyncio.wait_for(self.bot.fetch_user(uid), timeout=2.0)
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


# --- Invites Cog ---
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.allowed_installs(guilds=True, users=True)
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

    def invalidate_config_cache(self, guild_id: int) -> None:
        """Drop the guild's cached invite uses, then load them again in the background.

        Reloading right away keeps the next join credited (a cold cache records it as unknown).
        """
        if hasattr(self, "tracker") and self.tracker:
            self.tracker.invalidate_config_cache(guild_id)
            guild = self.bot.get_guild(guild_id)
            if guild is not None:
                try:
                    asyncio.get_running_loop().create_task(self.tracker.update_guild_cache(guild))
                except RuntimeError:
                    pass

    async def _get_db(self) -> Any:
        return getattr(self.bot, "db_manager", None)

    # --- Listeners ---
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        db = await self._get_db()
        for guild in self.bot.guilds:
            if getattr(self.bot, "guild_registry", None):
                if not await self.bot.guild_registry.is_config_active(guild.id, "invites"):
                    continue
            await self.tracker.update_guild_cache(guild)
            if db:
                try:
                    await db.record_guild_member_count(guild.id, guild.member_count)
                except Exception:
                    pass

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(guild.id, "invites"):
                return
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
            if getattr(self.bot, "guild_registry", None):
                if not await self.bot.guild_registry.is_config_active(invite.guild.id, "invites"):
                    return
            await self.tracker.update_guild_cache(invite.guild)

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite) -> None:
        if invite.guild and isinstance(invite.guild, discord.Guild):
            if getattr(self.bot, "guild_registry", None):
                if not await self.bot.guild_registry.is_config_active(invite.guild.id, "invites"):
                    return
            await self.tracker.update_guild_cache(invite.guild)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(member.guild.id, "invites"):
                return
        db = await self._get_db()
        if not db:
            return
        await self.tracker.resolve_join(member, db)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(member.guild.id, "invites"):
                return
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
                if getattr(self.bot, "guild_registry", None):
                    if not await self.bot.guild_registry.is_config_active(guild.id, "invites"):
                        continue
                await db.record_guild_member_count(guild.id, guild.member_count)
            except Exception:
                pass
        # Retention is the governance sweep's job (utils/db/governance.py), not this loop's.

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
                if getattr(self.bot, "guild_registry", None):
                    if not await self.bot.guild_registry.is_config_active(guild.id, "invites"):
                        continue
                roles_tiers = await db.get_invite_roles(guild.id)
                if not roles_tiers:
                    continue
                recruiter_stats = await db.get_all_recruiter_stats(guild.id)
                for uid, net in recruiter_stats.items():
                    await self.tracker.evaluate_invite_roles(guild, uid, db, precomputed_roles_tiers=roles_tiers, precomputed_net=net)
            except Exception as e:
                logger.debug(f"Invite role audit error in {guild.id}: {e}")
            await asyncio.sleep(0.075)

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
                title="Server Member Growth",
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
            msg = await interaction.followup.send(file=file, embed=embed, view=view)
            if hasattr(view, "message"):
                view.message = msg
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
            title=f"Recruiter Stats: {target.display_name}",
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
        msg = await interaction.followup.send(file=file, embed=embed, view=view)
        if hasattr(view, "message"):
            view.message = msg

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

    @app_commands.command(name="setup", description="Set up invite tracking, fake account rules and milestone roles")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def invites_setup_cmd(self, interaction: discord.Interaction) -> None:
        """Open the invites setup panel (public; results are sent ephemerally)."""
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            await send_result(interaction, "Run this in a server.", ok=False)
            return
        if not perm_check(interaction.user, "invites", "commands", "invites setup")[0]:
            await send_result(interaction, "You need **Manage Server** to set up invite tracking.", ok=False)
            return
        if not await self._get_db():
            await send_result(interaction, "The database is unavailable right now. Try again in a moment.", ok=False)
            return
        from cogs.server.invites_ui import InvitesSetupPanel

        await InvitesSetupPanel.open(interaction, self.bot)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Invites(bot))

