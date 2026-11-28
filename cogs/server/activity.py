from __future__ import annotations

import io
import math
import random
import logging
import asyncio
from collections import Counter
from datetime import datetime, date, timedelta, timezone
from typing import Optional, List, Dict, Any, Tuple, Union

import asyncpg
import discord
from discord import app_commands
from discord.ext import commands, tasks

import matplotlib
matplotlib.use("Agg")  # Non-interactive backend for server rendering
from matplotlib.figure import Figure

from utils.activity_cache import ACTIVITY_MAX_DAYS, activity_cache, clamp_days, point_weight
from utils.config_cache import ConfigCacheManager
from utils.decorators import require_bot_in_guild
from utils.permissions import require_perm
from utils.image_generator import ImageGenerator, LeaderboardEntry
from utils.rate_limiter import command_cooldown
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_card,
    create_v2_card_view,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    icon_button,
    nav_row,
)
from utils.members import ensure_chunked, resolve_member, resolve_members

logger = logging.getLogger("dexel.activity")


def get_channel_hierarchy_ids(channel: Any) -> Tuple[int, Optional[int], Optional[int]]:
    """Returns (channel_id, parent_id, category_id) for accurate multipliers and blacklists."""
    channel_id = getattr(channel, "id", None)
    parent_id = getattr(channel, "parent_id", None)
    category_id = getattr(channel, "category_id", None)
    if parent_id and not category_id:
        parent = getattr(channel, "parent", None)
        if parent:
            category_id = getattr(parent, "category_id", None)
    return channel_id, parent_id, category_id


def _render_activity_chart(
    target_name: str,
    target_rolling: List[float],
    comp_name: Optional[str],
    comp_rolling: Optional[List[float]],
    role_object_data: List[Tuple[int, Optional[discord.Role]]],
) -> io.BytesIO:
    """Synchronous CPU-bound Matplotlib chart generation with dark-mode styling (Issues 7.1 & 7.2)."""
    fig = Figure(figsize=(8.5, 4.2), dpi=120, facecolor="#111114")
    ax = fig.add_subplot(111)
    ax.set_facecolor("#111114")

    x_values = list(range(len(target_rolling)))
    ax.plot(
        x_values,
        target_rolling,
        "-",
        label=target_name,
        color="#FFFFFF",
        linewidth=2.0,
        zorder=5,
    )

    if comp_name and comp_rolling:
        x_values_comp = list(range(len(comp_rolling)))
        ax.plot(
            x_values_comp,
            comp_rolling,
            "--",
            label=comp_name,
            color="#EB459E",
            linewidth=1.8,
            zorder=4,
        )

    all_points = target_rolling + (comp_rolling or [])
    max_points = max(all_points) if all_points else 0.0

    MINOR_AXIS_STOP = 50
    if role_object_data:
        graph_height = max([
            role_object_data[-1][0] + MINOR_AXIS_STOP,
            math.ceil((max_points + 1) / MINOR_AXIS_STOP) * MINOR_AXIS_STOP
        ])
    else:
        graph_height = math.ceil((max_points + 1) / MINOR_AXIS_STOP) * MINOR_AXIS_STOP

    max_x = max(len(target_rolling), len(comp_rolling) if comp_rolling else 0)
    if max_x <= 0:
        max_x = 1
    if graph_height <= 0:
        graph_height = 50

    ax.set_xlim(0, max_x - 1 if max_x > 1 else 1)
    ax.set_ylim(0, graph_height)

    # Clean dark-mode grid and borders
    ax.grid(True, linestyle="--", linewidth=0.5, color="#222228", alpha=0.8, zorder=1)
    for spine in ax.spines.values():
        spine.set_color("#2A2A32")
        spine.set_linewidth(1.0)

    ax.tick_params(colors="#888899", labelsize=8.5)

    # Draw role tier milestone lines with right-margin labels (Issue 7.2)
    for tier_req, tier_role in role_object_data:
        if tier_req > graph_height:
            continue
        role_hex = f"#{tier_role.color.value or 0xFFFFFF:0>6X}" if (tier_role and getattr(tier_role, "color", None) is not None and tier_role.color.value != 0) else "#777788"
        ax.axhline(
            y=tier_req,
            color=role_hex,
            linestyle=":",
            linewidth=1.2,
            alpha=0.85,
            zorder=2,
        )
        if tier_role:
            ax.text(
                (max_x - 1) * 0.98 if max_x > 1 else 0.98,
                tier_req + (graph_height * 0.015),
                f"{tier_role.name} ({tier_req:,.0f} pts)",
                color=role_hex,
                fontsize=7.5,
                ha="right",
                va="bottom",
                fontweight="medium",
                zorder=3,
            )

    legend = ax.legend(
        loc="upper left",
        facecolor="#18181C",
        edgecolor="#2A2A32",
        fontsize=8.5,
        labelcolor="#EEEEEE",
    )
    if legend:
        legend.get_frame().set_linewidth(0.8)

    fig.tight_layout(pad=1.2)

    buf = io.BytesIO()
    fig.savefig(
        buf,
        bbox_inches="tight",
        pad_inches=0.1,
        format="png",
        facecolor=fig.get_facecolor(),
    )
    buf.seek(0)
    return buf


class LeaderboardPaginator(ModernV2LayoutView):
    """Components V2 Interactive paginator view for activity leaderboard with rendered image cards."""

    def __init__(
        self,
        guild: discord.Guild,
        raw_data: List[Tuple[int, Dict[str, Any], float]],
        author_id: int,
        per_page: int = 10,
        title: str = "Activity Leaderboard",
        window_days: int = 7,
        source_mode: str = "combined",
        caller_rank_str: str = "Unranked",
        caller_score: float = 0.0,
        bot: Optional[commands.Bot] = None,
    ):
        super().__init__(timeout=600.0)
        self.guild = guild
        self.raw_data = raw_data
        self.author_id = author_id
        self.per_page = per_page
        self.title = title
        self.window_days = window_days
        self.source_mode = source_mode
        self.caller_rank_str = caller_rank_str
        self.caller_score = caller_score
        self.bot = bot or getattr(getattr(self.guild, "_state", None), "_get_client", lambda: None)()
        self.current_page = 0
        self.total_pages = max(1, math.ceil(len(raw_data) / per_page)) if raw_data else 1
        self.image_gen = ImageGenerator()
        self.message: Optional[discord.Message] = None
        self._render_ts = int(discord.utils.utcnow().timestamp())
        self._build_layout()

    def get_attachment_filename(self) -> str:
        return f"activity_lb_{self.current_page}_{self._render_ts}.png"

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container()

        # Image Card MediaGallery
        container.add_item(
            discord.ui.MediaGallery(
                discord.MediaGalleryItem(f"attachment://{self.get_attachment_filename()}")
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        # Pager inside container: page count as text, chevron icon buttons
        if self.total_pages > 1:
            container.add_item(discord.ui.TextDisplay(f"-# Page {self.current_page + 1} of {self.total_pages}"))
        container.add_item(nav_row(
            icon_button(None, "prev", discord.ButtonStyle.secondary, self._on_prev,
                        disabled=(self.current_page == 0), custom_id="lb_prev"),
            icon_button(None, "forward", discord.ButtonStyle.secondary, self._on_next,
                        disabled=(self.current_page >= self.total_pages - 1), custom_id="lb_next"),
        ))
        self.add_item(container)

    async def render_current_page(self) -> io.BytesIO:
        start_idx = self.current_page * self.per_page
        end_idx = start_idx + self.per_page
        page_slice = self.raw_data[start_idx:end_idx]

        max_score = self.raw_data[0][2] if self.raw_data else 1.0
        if max_score <= 0:
            max_score = 1.0

        async def fetch_avatar_and_name(uid: int) -> Tuple[Optional[bytes], str]:
            member = None
            if self.guild:
                try:
                    member = await asyncio.wait_for(resolve_member(self.guild, uid), timeout=2.5)
                except Exception:
                    member = None

            user: Optional[Union[discord.Member, discord.User]] = member
            if not user and self.bot:
                user = self.bot.get_user(uid)
                if not user:
                    try:
                        user = await asyncio.wait_for(self.bot.fetch_user(uid), timeout=2.0)
                    except Exception:
                        user = None

            name = user.display_name if user else f"User {uid}"
            av_bytes = None
            if user:
                try:
                    av_bytes = await asyncio.wait_for(
                        user.display_avatar.with_format("png").with_size(64).read(),
                        timeout=2.5,
                    )
                except Exception:
                    try:
                        av_bytes = await asyncio.wait_for(user.display_avatar.read(), timeout=2.0)
                    except Exception:
                        av_bytes = None
            return av_bytes, name

        user_info = await asyncio.gather(*[fetch_avatar_and_name(uid) for uid, _, _ in page_slice])

        entries: List[LeaderboardEntry] = []
        for rank_offset, ((uid, bd, score), (av_bytes, name)) in enumerate(
            zip(page_slice, user_info), start=start_idx + 1
        ):
            msg_pts = bd.get("message", 0.0)
            vc_pts = bd.get("voice", 0.0)

            if self.source_mode == "text":
                sec_metric = f"{msg_pts:,.0f} text pts"
            elif self.source_mode == "voice":
                sec_metric = f"{vc_pts:,.0f} VC pts"
            else:
                sec_metric = f"{msg_pts:,.0f} text • {vc_pts:,.0f} VC"

            progress = min(1.0, max(0.0, score / max_score)) if max_score > 0 else 0.0

            entries.append(
                LeaderboardEntry(
                    rank=rank_offset,
                    name=name,
                    avatar_bytes=av_bytes,
                    primary_metric=f"{score:,.0f} pts",
                    secondary_metric=sec_metric,
                    progress=progress,
                    is_caller=(uid == self.author_id),
                )
            )

        badge_text = f"ROLLING {self.window_days}D"
        if self.source_mode == "text":
            badge_text += " • TEXT"
        elif self.source_mode == "voice":
            badge_text += " • VOICE"

        caller_status = f"Your Position: {self.caller_rank_str} • {self.caller_score:,.0f} pts"

        return await self.image_gen.generate_leaderboard_card(
            title=f"{self.guild.name}",
            subtitle=f"Activity Leaderboard • Rolling {self.window_days} Days",
            entries=entries,
            badge_text=badge_text,
            caller_rank_text=caller_status,
            guild_name=self.guild.name,
            accent_color="#EB459E",
        )

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        if self.current_page > 0:
            self.current_page -= 1
            self._render_ts = int(discord.utils.utcnow().timestamp())
            await interaction.response.defer()
            self._build_layout()
            buf = await self.render_current_page()
            file = discord.File(buf, filename=self.get_attachment_filename())
            await interaction.edit_original_response(attachments=[file], view=self)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        if self.current_page < self.total_pages - 1:
            self.current_page += 1
            self._render_ts = int(discord.utils.utcnow().timestamp())
            await interaction.response.defer()
            self._build_layout()
            buf = await self.render_current_page()
            file = discord.File(buf, filename=self.get_attachment_filename())
            await interaction.edit_original_response(attachments=[file], view=self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the command user can use these buttons.", ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        try:
            for item in self.children:
                if isinstance(item, discord.ui.Button):
                    item.disabled = True
                elif isinstance(item, discord.ui.ActionRow):
                    for sub in item.children:
                        if hasattr(sub, "disabled"):
                            sub.disabled = True
                elif hasattr(item, "disabled"):
                    item.disabled = True
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: Any) -> None:
        logger.exception("Error in LeaderboardPaginator", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while updating the leaderboard.", ephemeral=True)
        except Exception:
            pass


def _role_label(guild: discord.Guild, role_id: int) -> str:
    role = guild.get_role(role_id) if guild else None
    return f"@{role.name}" if role else f"role {role_id}"


@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.allowed_installs(guilds=True, users=True)
class Activity(commands.GroupCog, name="activity", description="Dexel Activity Tracking & Leaderboard Commands"):
    """Full-fledged Activity Tracking & Role Management System for Dexel."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._loaded: bool = False
        self._flush_lock = asyncio.Lock()
        self._eval_semaphore = asyncio.Semaphore(5)
        self.last_message: Dict[Tuple[int, int], datetime] = {}
        self.role_dm_cooldown: Dict[Tuple[int, int, int], datetime] = {}

        # Database flush buffers (aggregated rollups only)
        self.hourly_counts_buffer: Counter = Counter()
        self.daily_counts_buffer: Counter = Counter()
        self.hourly_events_buffer: Counter = Counter()
        self.daily_events_buffer: Counter = Counter()

        self.user_vc_task.start()
        self.db_flush_task.start()
        self.hourly_role_audit_task.start()
        self.cache_eviction_task.start()

    def cog_unload(self) -> None:
        self.user_vc_task.cancel()
        self.db_flush_task.cancel()
        self.hourly_role_audit_task.cancel()
        self.cache_eviction_task.cancel()
        if (
            self.hourly_counts_buffer
            or self.daily_counts_buffer
            or self.hourly_events_buffer
            or self.daily_events_buffer
        ):
            asyncio.create_task(self._emergency_flush())

    async def flush_buffers(self) -> None:
        """Public flush method for graceful bot shutdowns."""
        await self._do_flush()

    async def _safe_eval_role(
        self,
        member: discord.Member,
        trigger_channel: Optional[discord.abc.Messageable] = None,
    ) -> None:
        async with self._eval_semaphore:
            try:
                await self.evaluate_member_roles(member, trigger_channel=trigger_channel)
            except Exception as e:
                logger.warning(f"Error in async role evaluation for member {member.id}: {e}")

    def invalidate_config_cache(self, guild_id: int) -> None:
        """Cache invalidation hook for writers outside this cog (panels, dashboard)."""
        activity_cache.invalidate_leaderboard_cache(guild_id)
        if getattr(self.bot, "guild_registry", None):
            self.bot.guild_registry.invalidate(guild_id)
        if self.bot.db_manager:
            asyncio.create_task(self._reload_guild_cache(guild_id))

    @staticmethod
    def check_role_tier(guild: discord.Guild, role: Any, points: Any, editor: Any = None) -> Optional[str]:
        """Why this role tier can't be saved, or None. Shared by the panel and the commands."""
        try:
            pts = int(points)
        except (TypeError, ValueError):
            return "Required points must be a positive integer."
        if pts <= 0:
            return "Required points must be a positive integer."
        if role is None or getattr(role, "guild", guild).id != guild.id:
            return "That role isn't in this server."
        if role.is_default():
            return "Pick a normal role, not @everyone."
        if role.managed:
            return f"@{role.name} is managed by an integration, so Dexel can't give it out."
        me = guild.me
        if me is not None and role >= me.top_role:
            return f"@{role.name} is above Dexel's top role. Move Dexel's role above it first."
        if (
            editor is not None
            and hasattr(editor, "top_role")
            and getattr(editor, "id", None) != guild.owner_id
            and role >= editor.top_role
        ):
            return f"@{role.name} is at or above your top role, so you can't make it a tier."
        return None

    async def set_role_tier(
        self, guild: discord.Guild, role: discord.Role, points: int, editor: Any = None
    ) -> Tuple[bool, str]:
        """Adds or updates an activity role tier and syncs every cache. Returns (ok, message)."""
        problem = self.check_role_tier(guild, role, points, editor)
        if problem:
            return False, problem
        db = self.bot.db_manager
        if not db:
            return False, "Database unavailable. Try again in a moment."
        pts = int(points)
        await db.add_activity_role_tier(guild.id, role.id, pts)
        activity_cache.role_tiers[guild.id][role.id] = pts
        ConfigCacheManager.invalidate_guild(self.bot, guild.id, "activity")
        activity_cache.invalidate_leaderboard_cache(guild.id)
        asyncio.create_task(self.audit_guild_roles(guild))
        return True, f"@{role.name} now needs {pts:,} points."

    async def remove_role_tier(self, guild: discord.Guild, role_id: int) -> Tuple[bool, str]:
        """Removes an activity role tier and syncs every cache. Returns (ok, message)."""
        db = self.bot.db_manager
        if not db:
            return False, "Database unavailable. Try again in a moment."
        role_id = int(role_id)
        await db.remove_activity_role_tier(guild.id, role_id)
        activity_cache.role_tiers[guild.id].pop(role_id, None)
        ConfigCacheManager.invalidate_guild(self.bot, guild.id, "activity")
        activity_cache.invalidate_leaderboard_cache(guild.id)
        return True, f"Removed the {_role_label(guild, role_id)} tier."

    async def _reload_guild_cache(self, guild_id: int) -> None:
        try:
            if not self.bot.db_manager:
                return
            cfg = await self.bot.db_manager.get_module_config("activity", guild_id)
            activity_cache.set_guild_settings(guild_id, cfg)

            tiers = await self.bot.db_manager.get_guild_activity_role_tiers(guild_id)
            activity_cache.role_tiers[guild_id] = {t["role_id"]: t["required_points"] for t in tiers}

            db_mults = await self.bot.db_manager.get_guild_activity_multipliers(guild_id)
            guild_mults = {"base": 1.0, "text": 1.0, "voice": 1.0, "roles": {}, "channels": {}}
            for row in db_mults:
                m_type = row["multiplier_type"] if "multiplier_type" in row else row.get("type")
                m_val = float(row["multiplier"])
                if m_type in ("base", "text", "voice"):
                    guild_mults[m_type] = m_val
                elif m_type == "role":
                    guild_mults["roles"][row["target_id"]] = m_val
                elif m_type == "channel":
                    guild_mults["channels"][row["target_id"]] = m_val
            activity_cache.multipliers[guild_id] = guild_mults

            blacklists = await self.bot.db_manager.get_guild_activity_blacklists(guild_id)
            guild_bl = {"channels": set(), "text_roles": set(), "vc_roles": set()}
            for row in blacklists:
                b_type = row["blacklist_type"] if "blacklist_type" in row else row.get("type")
                t_id = row["target_id"]
                if b_type == "channel":
                    guild_bl["channels"].add(t_id)
                elif b_type == "text_role":
                    guild_bl["text_roles"].add(t_id)
                elif b_type == "vc_role":
                    guild_bl["vc_roles"].add(t_id)
            activity_cache.blacklists[guild_id] = guild_bl

            if cfg.get("enabled"):
                if not activity_cache.is_guild_ready(guild_id) and activity_cache.is_ready:
                    await activity_cache.load_guild(self.bot.db_manager, guild_id)
            else:
                activity_cache.forget_guild(guild_id)
            activity_cache.invalidate_leaderboard_cache(guild_id)
        except Exception as e:
            logger.error(f"Failed to reload guild activity cache for {guild_id}: {e}")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._loaded:
            return
        if self.bot.db_manager:
            try:
                await activity_cache.load_from_db(self.bot.db_manager)
                self._loaded = True
            except Exception as e:
                logger.exception(f"Failed to load activity cache on ready: {e}")

    # --- DM Notification Helpers ---
    async def send_dm_notification(self, member: discord.Member, view: discord.ui.View) -> None:
        if not self.bot.db_manager:
            return
        try:
            enabled = await self.bot.db_manager.get_user_notification_setting(member.id)
            if enabled:
                await member.send(view=view)
        except Exception:
            pass  # User DMs closed, blocked, or database error

    # --- Role Evaluation Engine ---
    async def evaluate_member_roles(
        self,
        member: discord.Member,
        trigger_channel: Optional[discord.abc.Messageable] = None,
    ) -> None:
        """Evaluate and manage activity role tiers for a member."""
        if member.bot or not member.guild or not member.guild.me.guild_permissions.manage_roles:
            return
        # Points are incomplete until this server's points are loaded; evaluating now would read 0 points and strip
        # every tier role (seen after restarts, re-joins and turning Activity on).
        guild = member.guild
        guild_id = guild.id
        if not activity_cache.is_guild_ready(guild_id):
            return
        # Opted-out members have no tracked points; leave their roles alone instead of "demoting" them.
        if activity_cache.is_user_opted_out(member.id):
            return
        settings = activity_cache.get_settings(guild_id)
        role_tiers_dict = activity_cache.role_tiers.get(guild_id, {})
        if not role_tiers_dict:
            return

        window_days = settings.get("activity_window_days", 7)
        remove_old_roles = settings.get("remove_old_roles", False)

        user_points = activity_cache.get_user_total_points(guild_id, member.id, window_days)
        sorted_tiers = sorted(role_tiers_dict.items(), key=lambda x: x[1], reverse=True)

        # Identify existing highest role tier member currently has (before changes)
        current_highest_role: Optional[discord.Role] = None
        current_highest_threshold = 0
        for r_id, r_thresh in sorted_tiers:
            r = guild.get_role(r_id)
            if r and r in member.roles:
                current_highest_role = r
                current_highest_threshold = r_thresh
                break

        added_top_role = False
        promotion_announced = False
        bot_top_role = guild.me.top_role
        now_utc = discord.utils.utcnow().replace(tzinfo=None)

        for role_id, threshold in sorted_tiers:
            role = guild.get_role(role_id)
            if not role or bot_top_role.position <= role.position or role.is_default() or role.managed:
                continue

            if user_points >= threshold:
                if not added_top_role or not remove_old_roles:
                    if role not in member.roles:
                        try:
                            await member.add_roles(role, reason="Dexel Activity Tier Gained")
                            logger.info(f"Assigned activity role {role.name} to {member} in {guild.name}")

                            # Single Highest-Tier Promotion Guard:
                            # Only trigger public celebration / levelup card for the single highest new tier gained.
                            is_promotion = (not promotion_announced) and (
                                (current_highest_role is None) or (threshold > current_highest_threshold)
                            )
                            added_top_role = True

                            if is_promotion:
                                promotion_announced = True
                                old_name = current_highest_role.name if current_highest_role else "No Tier"
                                old_tier_for_card = current_highest_role.name if current_highest_role else None
                                current_highest_role = role
                                current_highest_threshold = threshold

                                # Build formatted announcement text
                                template = settings.get(
                                    "role_gain_message",
                                    "{user} reached the **{role}** activity tier in **{server}** with **{points}** points!"
                                )

                                def build_announcement(for_dm: bool = False) -> str:
                                    role_mention_str = role.name if for_dm else role.mention
                                    return (
                                        template.replace("{{user}}", member.mention)
                                        .replace("{user}", member.mention)
                                        .replace("{{username}}", member.display_name)
                                        .replace("{username}", member.display_name)
                                        .replace("{{role}}", role.name)
                                        .replace("{role}", role.name)
                                        .replace("{{role_name}}", role.name)
                                        .replace("{role_name}", role.name)
                                        .replace("{{role_mention}}", role_mention_str)
                                        .replace("{role_mention}", role_mention_str)
                                        .replace("{{old_role}}", old_name)
                                        .replace("{old_role}", old_name)
                                        .replace("{{server}}", guild.name)
                                        .replace("{server}", guild.name)
                                        .replace("{{guild}}", guild.name)
                                        .replace("{guild}", guild.name)
                                        .replace("{{points}}", f"{user_points:,.0f}")
                                        .replace("{points}", f"{user_points:,.0f}")
                                        .replace("{{window}}", str(window_days))
                                        .replace("{window}", str(window_days))
                                    )

                                formatted_msg_dm = build_announcement(for_dm=True)
                                formatted_msg_chan = build_announcement(for_dm=False)

                                # Generate Level-Up Card image
                                role_color = role.color if role.color.value != 0 else COLOR_DEFAULT
                                accent_hex = f"#{int(role_color):06X}"

                                card_bytes: Optional[bytes] = None
                                try:
                                    card_buf = await ImageGenerator().generate_levelup_card(
                                        member,
                                        old_tier_name=old_tier_for_card,
                                        new_tier_name=role.name,
                                        points=user_points,
                                        accent_color=accent_hex,
                                    )
                                    card_bytes = card_buf.getvalue()
                                    del card_buf
                                except Exception as img_err:
                                    logger.warning(f"Failed to generate levelup card for {member.id}: {img_err}")

                                # --- Dispatch 1: DMs (if enabled) ---
                                if settings.get("notify_dm", True):
                                    try:
                                        dm_enabled = await self.bot.db_manager.get_user_notification_setting(member.id)
                                        if dm_enabled:
                                            if card_bytes:
                                                dm_file = discord.File(io.BytesIO(card_bytes), filename="levelup.png")
                                                await member.send(content=formatted_msg_dm, file=dm_file)
                                            else:
                                                await member.send(content=formatted_msg_dm)
                                    except Exception:
                                        pass  # DMs closed or blocked

                                # --- Dispatch 2: Dedicated Channel (if enabled) ---
                                raw_ded_id = settings.get("dedicated_channel_id")
                                ded_chan_id: Optional[int] = None
                                if raw_ded_id:
                                    try:
                                        ded_chan_id = int(raw_ded_id)
                                    except (ValueError, TypeError):
                                        ded_chan_id = None

                                if settings.get("notify_dedicated_channel", False) and ded_chan_id:
                                    ded_chan = guild.get_channel(ded_chan_id) or self.bot.get_channel(ded_chan_id)
                                    if not ded_chan:
                                        try:
                                            ded_chan = await asyncio.wait_for(self.bot.fetch_channel(ded_chan_id), timeout=3.0)
                                        except Exception:
                                            ded_chan = None

                                    can_send_ded = True
                                    if isinstance(ded_chan, discord.abc.GuildChannel):
                                        can_send_ded = ded_chan.permissions_for(guild.me).send_messages

                                    if ded_chan and hasattr(ded_chan, "send") and can_send_ded:
                                        safe_mentions = discord.AllowedMentions(roles=False, users=[member], everyone=False)
                                        if card_bytes:
                                            try:
                                                chan_file = discord.File(io.BytesIO(card_bytes), filename="levelup.png")
                                                await ded_chan.send(content=formatted_msg_chan, file=chan_file, allowed_mentions=safe_mentions)
                                            except (discord.Forbidden, Exception) as send_err:
                                                try:
                                                    await ded_chan.send(content=formatted_msg_chan, allowed_mentions=safe_mentions)
                                                except Exception as ded_err:
                                                    logger.warning(f"Failed to send level-up text to dedicated channel {ded_chan_id}: {ded_err}")
                                        else:
                                            try:
                                                await ded_chan.send(content=formatted_msg_chan, allowed_mentions=safe_mentions)
                                            except Exception as ded_err:
                                                logger.warning(f"Failed to send level-up card to dedicated channel {ded_chan_id}: {ded_err}")

                                # --- Dispatch 3: Current Channel (if enabled) ---
                                is_same_as_ded = (
                                    settings.get("notify_dedicated_channel", False)
                                    and ded_chan_id is not None
                                    and ded_chan_id == getattr(trigger_channel, "id", None)
                                )
                                can_send_trig = True
                                if isinstance(trigger_channel, discord.abc.GuildChannel):
                                    can_send_trig = trigger_channel.permissions_for(guild.me).send_messages

                                if (
                                    settings.get("notify_current_channel", False)
                                    and trigger_channel
                                    and hasattr(trigger_channel, "send")
                                    and can_send_trig
                                    and not is_same_as_ded
                                ):
                                    safe_mentions = discord.AllowedMentions(roles=False, users=[member], everyone=False)
                                    if card_bytes:
                                        try:
                                            cur_file = discord.File(io.BytesIO(card_bytes), filename="levelup.png")
                                            await trigger_channel.send(content=formatted_msg_chan, file=cur_file, allowed_mentions=safe_mentions)
                                        except (discord.Forbidden, Exception):
                                            try:
                                                await trigger_channel.send(content=formatted_msg_chan, allowed_mentions=safe_mentions)
                                            except Exception as cur_err:
                                                logger.warning(f"Failed to send level-up text to current channel: {cur_err}")
                                    else:
                                        try:
                                            await trigger_channel.send(content=formatted_msg_chan, allowed_mentions=safe_mentions)
                                        except Exception as cur_err:
                                            logger.warning(f"Failed to send level-up card to current channel: {cur_err}")

                        except Exception as e:
                            logger.warning(f"Failed to add role {role.id} to {member.id}: {e}")
                    else:
                        added_top_role = True
                elif remove_old_roles:
                    if role in member.roles:
                        try:
                            await member.remove_roles(role, reason="Dexel Activity Tier Replaced")
                            logger.info(f"Removed lower activity role {role.name} from {member} in {guild.name}")
                        except Exception as e:
                            logger.warning(f"Failed to remove role {role.id} from {member.id}: {e}")
            elif user_points < threshold and role in member.roles:
                try:
                    await member.remove_roles(role, reason="Dexel Activity Point Threshold Lost")
                    logger.info(f"Stripped activity role {role.name} from {member} in {guild.name}")

                    # DM Demotion Notification (debounced, DM only per requirement)
                    if settings.get("notify_dm", True):
                        dm_key = (guild_id, member.id, role.id)
                        last_dm = self.role_dm_cooldown.get(dm_key)
                        if not last_dm or (now_utc - last_dm) > timedelta(hours=1):
                            self.role_dm_cooldown[dm_key] = now_utc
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
    def _award(self, guild_id: int, user_id: int, source: str, now: datetime, points: float) -> None:
        """Add points and one event to memory and to the database buffers (hour keys are UTC-aware)."""
        activity_cache.add_point(guild_id, user_id, source, now, points=points, count=1)
        hour_dt = now.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
        day_date = now.date()
        b_key = (guild_id, user_id, source)
        self.hourly_counts_buffer[(*b_key, hour_dt)] += points
        self.daily_counts_buffer[(*b_key, day_date)] += points
        self.hourly_events_buffer[(*b_key, hour_dt)] += 1
        self.daily_events_buffer[(*b_key, day_date)] += 1

    def forget_user(self, user_id: int) -> None:
        """Drop a user's unflushed points (opt-out or data erasure) so they are never written after the fact."""
        for buf in (self.hourly_counts_buffer, self.daily_counts_buffer,
                    self.hourly_events_buffer, self.daily_events_buffer):
            for key in [k for k in buf if k[1] == user_id]:
                del buf[key]
        for key in [k for k in self.last_message if k[1] == user_id]:
            del self.last_message[key]

    @commands.Cog.listener("on_message")
    async def on_activity_message(self, message: discord.Message) -> None:
        if not message.guild or not isinstance(message.author, discord.Member) or message.author.bot:
            return

        guild_id = message.guild.id
        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(guild_id, "activity"):
                return

        author = message.author

        # Early-exit: Check if author opted out of activity tracking (Privacy)
        if activity_cache.is_user_opted_out(author.id):
            return

        # 1. Early-exit: Check 1-minute per-user cooldown first before computing role sets/blacklists
        now = discord.utils.utcnow().replace(tzinfo=None)
        key = (guild_id, author.id)
        last_time = self.last_message.get(key)
        if last_time and (now - last_time) < timedelta(minutes=1):
            return

        channel = message.channel
        channel_id, parent_id, category_id = get_channel_hierarchy_ids(channel)

        blacklists = activity_cache.blacklists[guild_id]
        chan_bl = blacklists.get("channels", set())
        if channel_id in chan_bl or (parent_id and parent_id in chan_bl) or (category_id and category_id in chan_bl):
            return

        author_role_ids = set(r.id for r in author.roles)
        if author_role_ids.intersection(blacklists.get("text_roles", set())):
            return

        self.last_message[key] = now

        # Calculate effective multiplier (base * text/voice * role * channel * category)
        mult = activity_cache.get_effective_multiplier(
            guild_id,
            channel_id=channel_id,
            member=author,
            source="text",
            parent_channel_id=parent_id,
            category_id=category_id,
        )
        awarded_pts = point_weight("message") * mult

        self._award(guild_id, author.id, "message", now, awarded_pts)

        # Evaluate role tier
        await self._safe_eval_role(author, trigger_channel=message.channel)

    # --- Voice Tracking Task (Every 60 Seconds) ---
    @tasks.loop(minutes=1)
    async def user_vc_task(self) -> None:
        now = discord.utils.utcnow().replace(tzinfo=None)

        for guild in self.bot.guilds:
            try:
                guild_id = guild.id
                if getattr(self.bot, "guild_registry", None):
                    if not await self.bot.guild_registry.is_config_active(guild_id, "activity"):
                        continue

                blacklists = activity_cache.blacklists[guild_id]
                chan_bl = blacklists.get("channels", set())

                channels = list(guild.voice_channels) + list(guild.stage_channels)
                for vc in channels:
                    vc_id, parent_id, category_id = get_channel_hierarchy_ids(vc)
                    if (
                        vc_id in chan_bl
                        or (parent_id and parent_id in chan_bl)
                        or (category_id and category_id in chan_bl)
                        or vc == guild.afk_channel
                    ):
                        continue

                    # Filter eligible members: must be non-bot, not opted-out, and active (unmuted, undeafened, non-AFK, not suppressed)
                    eligible_members = []
                    vc_role_bl = blacklists.get("vc_roles", set())
                    for m in vc.members:
                        if m.bot or activity_cache.is_user_opted_out(m.id):
                            continue
                        if vc_role_bl and any(r.id in vc_role_bl for r in m.roles):
                            continue  # blacklisted members neither earn nor count toward the 2-person rule
                        vs = m.voice
                        if not vs or any((
                            vs.deaf, vs.mute, vs.self_deaf, vs.self_mute, vs.afk, getattr(vs, "suppress", False)
                        )):
                            continue
                        eligible_members.append(m)

                    if len(eligible_members) < 2:
                        continue  # Require at least 2 active, non-deafened, non-muted non-bot members

                    for member in eligible_members:
                        try:
                            # Calculate effective multiplier (base * text/voice * role * channel * category)
                            mult = activity_cache.get_effective_multiplier(
                                guild_id,
                                channel_id=vc.id,
                                member=member,
                                source="voice",
                                parent_channel_id=parent_id,
                                category_id=category_id,
                            )
                            awarded_pts = point_weight("voice") * mult

                            self._award(guild_id, member.id, "voice", now, awarded_pts)

                            # Decouple role evaluation from voice loop via semaphore
                            asyncio.create_task(self._safe_eval_role(member, trigger_channel=vc))
                        except Exception as e:
                            logger.warning(f"Error processing VC activity for member {member.id} in guild {guild_id}: {e}")
            except Exception as e:
                logger.exception(f"Error in user_vc_task for guild {getattr(guild, 'id', None)}: {e}")

    @user_vc_task.before_loop
    async def before_user_vc_task(self) -> None:
        await self.bot.wait_until_ready()

    async def _emergency_flush(self) -> None:
        """Immediately flush buffered activity points and counts on unload."""
        try:
            await self._do_flush()
        except Exception as e:
            logger.error(f"Error during emergency activity flush: {e}")

    async def _do_flush(self) -> None:
        """Write buffered points. Connection errors put the batch back for the next tick; any other error drops it
        (logged), so one bad row can't block every later flush and grow the buffers without end."""
        async with self._flush_lock:
            if not self.bot.db_manager:
                return
            buffers = (self.hourly_counts_buffer, self.hourly_events_buffer,
                       self.daily_counts_buffer, self.daily_events_buffer)
            if not any(buffers):
                return
            h_pts, h_ev, d_pts, d_ev = (dict(b) for b in buffers)
            for b in buffers:
                b.clear()
            hourly_records = [(g, u, src, hr, h_pts.get((g, u, src, hr), 0.0), h_ev.get((g, u, src, hr), 0))
                              for (g, u, src, hr) in set(h_pts) | set(h_ev)]
            daily_records = [(g, u, src, dy, d_pts.get((g, u, src, dy), 0.0), d_ev.get((g, u, src, dy), 0))
                             for (g, u, src, dy) in set(d_pts) | set(d_ev)]
            try:
                await self.bot.db_manager.flush_activity_data(
                    hourly_counts=hourly_records, daily_counts=daily_records)
            except (
                asyncpg.PostgresConnectionError,
                asyncpg.ConnectionDoesNotExistError,
                asyncpg.QueryCanceledError,
                ConnectionResetError,
                TimeoutError,
                asyncio.TimeoutError,
                OSError,
            ) as conn_err:
                logger.warning(
                    f"[Activity] Transient DB issue while flushing ({type(conn_err).__name__}: {conn_err or 'timeout'}). "
                    "Retrying next tick..."
                )
                for snap, buf in zip((h_pts, h_ev, d_pts, d_ev), buffers):
                    for k, v in snap.items():
                        buf[k] += v
            except Exception as e:
                logger.error(
                    f"Dropped {len(hourly_records)} hourly / {len(daily_records)} daily activity rows that failed to "
                    f"write ({type(e).__name__}): {e}", exc_info=True)

    # --- DB Batch Flush Task (Every 60 Seconds) ---
    @tasks.loop(minutes=1)
    async def db_flush_task(self) -> None:
        await self._do_flush()

    @db_flush_task.before_loop
    async def before_db_flush_task(self) -> None:
        await self.bot.wait_until_ready()

    async def audit_guild_roles(self, guild: discord.Guild) -> None:
        """Audit and evaluate activity roles for all qualifying members in a guild."""
        try:
            role_tiers_dict = activity_cache.role_tiers.get(guild.id, {})
            if not role_tiers_dict:
                return

            await ensure_chunked(guild)

            members_to_check = set()
            for role_id in role_tiers_dict.keys():
                role = guild.get_role(role_id)
                if role:
                    members_to_check.update(role.members)  # cache-ok: list loaded just above

            # Also include recent active earners from the guild (both hourly and daily windows)
            earner_uids = (
                set(activity_cache.hourly_points.get(guild.id, {}).keys())
                | set(activity_cache.daily_points.get(guild.id, {}).keys())
            )
            earners = await resolve_members(guild, earner_uids)
            for m in earners.values():
                if not m.bot:
                    members_to_check.add(m)

            for member in members_to_check:
                try:
                    await self.evaluate_member_roles(member)
                    await asyncio.sleep(0.05)
                except Exception as e:
                    logger.warning(f"Error auditing activity roles for member {member.id} in {guild.id}: {e}")
        except Exception as e:
            logger.exception(f"Error in audit_guild_roles for guild {getattr(guild, 'id', None)}: {e}")

    # --- Hourly Audit Task ---
    @tasks.loop(hours=1)
    async def hourly_role_audit_task(self) -> None:
        logger.debug("Executing hourly activity role audit sweep...")
        if not activity_cache.is_ready:
            # The first run fires at startup alongside on_ready's load; retry a failed load here
            if self.bot.db_manager:
                try:
                    await activity_cache.load_from_db(self.bot.db_manager)
                except Exception as e:
                    logger.warning(f"Activity cache not ready; skipping role audit (load failed: {e})")
                    return
            if not activity_cache.is_ready:
                logger.info("Activity cache not ready; skipping role audit this cycle.")
                return
        for guild in self.bot.guilds:
            try:
                if not await self.bot.guild_registry.is_config_active(guild.id, "activity"):
                    continue
                await self.audit_guild_roles(guild)
            except Exception as e:
                logger.exception(f"Error in hourly_role_audit_task for guild {getattr(guild, 'id', None)}: {e}")

    @hourly_role_audit_task.before_loop
    async def before_hourly_role_audit_task(self) -> None:
        await self.bot.wait_until_ready()

    # --- Daily Cache Eviction Task ---
    @tasks.loop(hours=24)
    async def cache_eviction_task(self) -> None:
        """Periodic sweep to evict expired activity buckets, prune raw logs, and prune memory caches."""
        try:
            activity_cache.evict_expired()
            now = discord.utils.utcnow().replace(tzinfo=None)
            cutoff = now - timedelta(minutes=10)
            for key in list(self.last_message.keys()):
                if self.last_message[key] < cutoff:
                    del self.last_message[key]
            dm_cutoff = now - timedelta(hours=24)
            for key in list(self.role_dm_cooldown.keys()):
                if self.role_dm_cooldown[key] < dm_cutoff:
                    del self.role_dm_cooldown[key]

            # Database retention is owned by the governance sweep (utils/db/governance.py), not this cog.
        except Exception as e:
            logger.exception(f"Error in cache_eviction_task: {e}")

    @cache_eviction_task.before_loop
    async def before_cache_eviction_task(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener("on_guild_role_delete")
    async def on_activity_role_delete(self, role: discord.Role) -> None:
        guild_id = role.guild.id
        # 1. Prune from role tiers
        if guild_id in activity_cache.role_tiers and role.id in activity_cache.role_tiers[guild_id]:
            del activity_cache.role_tiers[guild_id][role.id]
            if self.bot.db_manager:
                try:
                    await self.bot.db_manager.remove_activity_role_tier(guild_id, role.id)
                except Exception as e:
                    logger.warning(f"Failed to remove deleted role {role.id} from activity tiers DB: {e}")

        # 2. Prune from blacklists
        if guild_id in activity_cache.blacklists:
            bl = activity_cache.blacklists[guild_id]
            if role.id in bl.get("text_roles", set()):
                bl["text_roles"].discard(role.id)
                if self.bot.db_manager:
                    try:
                        await self.bot.db_manager.remove_activity_blacklist(guild_id, role.id, "text_role")
                    except Exception as e:
                        logger.warning(f"Failed to remove deleted role {role.id} from text_roles blacklist DB: {e}")
            if role.id in bl.get("vc_roles", set()):
                bl["vc_roles"].discard(role.id)
                if self.bot.db_manager:
                    try:
                        await self.bot.db_manager.remove_activity_blacklist(guild_id, role.id, "vc_role")
                    except Exception as e:
                        logger.warning(f"Failed to remove deleted role {role.id} from vc_roles blacklist DB: {e}")

        # 3. Prune from multipliers
        if guild_id in activity_cache.multipliers:
            mults = activity_cache.multipliers[guild_id]
            if role.id in mults.get("roles", {}):
                del mults["roles"][role.id]
                if self.bot.db_manager:
                    try:
                        await self.bot.db_manager.remove_activity_multiplier(guild_id, role.id, "role")
                    except Exception as e:
                        logger.warning(f"Failed to remove deleted role {role.id} from multipliers DB: {e}")

    @commands.Cog.listener("on_guild_channel_delete")
    async def on_activity_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        guild_id = channel.guild.id
        chan_id = channel.id

        # 1. Prune from blacklists
        if guild_id in activity_cache.blacklists:
            bl = activity_cache.blacklists[guild_id]
            if chan_id in bl.get("channels", set()):
                bl["channels"].discard(chan_id)
                if self.bot.db_manager:
                    try:
                        await self.bot.db_manager.remove_activity_blacklist(guild_id, chan_id, "channel")
                    except Exception as e:
                        logger.warning(f"Failed to remove deleted channel {chan_id} from blacklist DB: {e}")

        # 2. Prune from multipliers
        if guild_id in activity_cache.multipliers:
            mults = activity_cache.multipliers[guild_id]
            if chan_id in mults.get("channels", {}):
                del mults["channels"][chan_id]
                if self.bot.db_manager:
                    try:
                        await self.bot.db_manager.remove_activity_multiplier(guild_id, chan_id, "channel")
                    except Exception as e:
                        logger.warning(f"Failed to remove deleted channel {chan_id} from multipliers DB: {e}")

        # 3. Clear dedicated_channel_id if it was deleted
        settings = activity_cache.guild_settings.get(guild_id)
        if settings and settings.get("dedicated_channel_id") == chan_id:
            settings["dedicated_channel_id"] = None
            if self.bot.db_manager:
                try:
                    await self.bot.db_manager.update_module_config("activity", guild_id, dedicated_channel_id=None)
                except Exception as e:
                    logger.warning(f"Failed to clear deleted dedicated channel {chan_id} in DB: {e}")

    @commands.Cog.listener("on_guild_remove")
    async def on_activity_guild_remove(self, guild: discord.Guild) -> None:
        guild_id = guild.id
        activity_cache.guild_settings.pop(guild_id, None)
        activity_cache.role_tiers.pop(guild_id, None)
        activity_cache.multipliers.pop(guild_id, None)
        activity_cache.blacklists.pop(guild_id, None)
        activity_cache.forget_guild(guild_id)

    @commands.Cog.listener("on_guild_join")
    async def on_activity_guild_join(self, guild: discord.Guild) -> None:
        """Re-adds within the 14-day grace keep their points in the database: reload them before any role audit."""
        await self._reload_guild_cache(guild.id)

    # --- Slash Commands ---
    @app_commands.command(name="leaderboard", description="View the server activity leaderboard")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    @app_commands.describe(
        days="Days to look back, up to 365 (default: the server window)",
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
        days: Optional[app_commands.Range[int, 1, ACTIVITY_MAX_DAYS]] = None,
        source: Optional[str] = "combined"
    ) -> None:
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        settings = activity_cache.get_settings(guild.id)
        window_days = clamp_days(days or settings.get("activity_window_days", 7))

        await interaction.response.defer()

        is_mod_on = await self.bot.guild_registry.is_config_active(guild.id, "activity") if getattr(self.bot, "guild_registry", None) else True
        src_mode = source or "combined"
        leaderboard_data = activity_cache.get_guild_leaderboard(guild.id, window_days, source=src_mode)

        if not leaderboard_data:
            paused_notice = "\n\n*(Note: Activity tracking is currently paused in this server.)*" if not is_mod_on else ""
            view = create_v2_card_view(
                title="Activity Leaderboard",
                description=(
                    f"No activity records found for this server within the last **{window_days} days**.\n\n"
                    f"{EMOJI_REPLYCONT} Chat in text channels or hang out in voice channels to earn points.\n"
                    f"{EMOJI_REPLY} Server admins can configure multipliers and role tiers using `/activity setup`.{paused_notice}"
                ),
                accent_color=COLOR_DEFAULT,
            )
            await interaction.followup.send(view=view)
            return

        caller_rank_str = "Unranked"
        caller_score = 0.0

        for rank, (uid, bd, score) in enumerate(leaderboard_data, start=1):
            if uid == interaction.user.id:
                caller_rank_str = f"#{rank}"
                caller_score = score
                break

        title_suffix = " (Text Only)" if src_mode == "text" else " (Voice Only)" if src_mode == "voice" else ""
        paginator = LeaderboardPaginator(
            guild=guild,
            raw_data=leaderboard_data,
            author_id=interaction.user.id,
            title=f"Activity Leaderboard ({window_days} Days){title_suffix}",
            window_days=window_days,
            source_mode=src_mode,
            caller_rank_str=caller_rank_str,
            caller_score=caller_score,
            bot=self.bot,
        )
        buf = await paginator.render_current_page()
        file = discord.File(buf, filename=paginator.get_attachment_filename())
        msg = await interaction.followup.send(file=file, view=paginator)
        paginator.message = msg

    @app_commands.command(name="roles", description="View configured activity role tiers and requirements")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def activity_roles(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer()

        await ensure_chunked(guild)

        is_mod_on = await self.bot.guild_registry.is_config_active(guild.id, "activity") if getattr(self.bot, "guild_registry", None) else True
        settings = activity_cache.get_settings(guild.id)
        window_days = settings.get("activity_window_days", 7)
        role_tiers = sorted(activity_cache.role_tiers.get(guild.id, {}).items(), key=lambda x: x[1], reverse=True)

        paused_notice = "*(Note: Activity tracking is currently paused in this server.)*\n\n" if not is_mod_on else ""

        if not role_tiers:
            view = create_v2_card_view(
                title="Activity Role Tiers",
                description=(
                    f"{paused_notice}No activity role tiers have been set up for this server yet.\n"
                    "Admins can set up tiers using `/activity setup`."
                ),
                accent_color=COLOR_DEFAULT,
            )
            await interaction.followup.send(view=view)
            return

        fields = []
        for role_id, req in role_tiers:
            role = guild.get_role(role_id)
            if role:
                member_count = len(role.members)  # cache-ok: list loaded above
                fields.append((
                    role.name,
                    f"{EMOJI_REPLYCONT} Role: {role.mention}\n{EMOJI_REPLYCONT} Required: **{req:,} pts**\n{EMOJI_REPLY} Current Members: **{member_count:,}**",
                    False
                ))

        view = create_v2_card_view(
            title="Activity Role Tiers",
            description=f"{paused_notice}Activity is calculated over a rolling window of **{window_days} days**.",
            fields=fields,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view)

    @app_commands.command(name="graph", description="Generate a visual graph of user activity over time")
    @command_cooldown(1, 5.0)
    @require_bot_in_guild()
    @app_commands.describe(
        user="User to graph (default: yourself)",
        compare_with="Optional second user to compare activity against",
        days="Days to show, up to 365 (default: the server window)"
    )
    async def activity_graph(
        self,
        interaction: discord.Interaction,
        user: Optional[discord.Member] = None,
        compare_with: Optional[discord.Member] = None,
        days: Optional[app_commands.Range[int, 2, ACTIVITY_MAX_DAYS]] = None
    ) -> None:
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        target = user or interaction.user
        if not isinstance(target, discord.Member):
            target = guild.get_member(target.id) or target  # cache-ok: slash option, Discord resolves members

        comp_target: Optional[discord.Member] = None
        if compare_with:
            comp_target = compare_with if isinstance(compare_with, discord.Member) else guild.get_member(compare_with.id)  # cache-ok: slash option, Discord resolves members

        # Privacy opt-out checks: allow self-view, block others
        if target.id != interaction.user.id and activity_cache.is_user_opted_out(target.id):
            view = create_v2_card_view(
                title="Privacy Notice",
                description=f"**{target.display_name}** has opted out of public activity tracking.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if comp_target and comp_target.id != interaction.user.id and activity_cache.is_user_opted_out(comp_target.id):
            view = create_v2_card_view(
                title="Privacy Notice",
                description=f"**{comp_target.display_name}** has opted out of public activity tracking.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        settings = activity_cache.get_settings(guild.id)
        guild_window = clamp_days(settings.get("activity_window_days", 7))
        # Each point is what a role check would see that day: points over the server window ending that day. That
        # needs `guild_window - 1` days of history before the first point, all inside the kept horizon.
        longest = ACTIVITY_MAX_DAYS - guild_window
        window_days = max(2, min(longest, days or guild_window))

        await interaction.response.defer()

        is_mod_on = await self.bot.guild_registry.is_config_active(guild.id, "activity") if getattr(self.bot, "guild_registry", None) else True

        # Same window rule as role checks: a point for day D sums day D and the `guild_window` days before it.
        span = guild_window + 1
        today = discord.utils.utcnow().date()
        graph_start = today - timedelta(days=window_days - 1)
        history_start = graph_start - timedelta(days=guild_window)

        def compute_rolling(target_m: discord.Member) -> List[float]:
            bucketed = activity_cache.get_bucketed_points(guild.id, target_m.id, "day")
            raw_points = []
            for offset in range(window_days + guild_window):
                counter = bucketed.get(history_start + timedelta(days=offset))
                raw_points.append((counter.get("message", 0.0) + counter.get("voice", 0.0)) if counter else 0.0)
            r_points = []
            r_total = 0.0
            for idx, p in enumerate(raw_points):
                r_total += p
                if idx >= span:
                    r_total -= raw_points[idx - span]
                if idx >= span - 1:
                    r_points.append(r_total)
            return r_points

        target_rolling = compute_rolling(target)
        comp_rolling = compute_rolling(comp_target) if comp_target else []

        all_points = target_rolling + comp_rolling
        if not all_points or sum(all_points) == 0:
            paused_notice = "\n\n*(Note: Activity tracking is currently paused in this server.)*" if not is_mod_on else ""
            view = create_v2_card_view(
                title="Activity Graph",
                description=f"They've not sent any messages or joined voice channels that I can graph.{paused_notice}",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.followup.send(view=view)
            return

        role_tiers = sorted(activity_cache.role_tiers.get(guild.id, {}).items(), key=lambda x: x[1])
        role_object_data = [
            (req, guild.get_role(r_id))
            for r_id, req in role_tiers
            if guild.get_role(r_id)
        ]

        buf = await asyncio.to_thread(
            _render_activity_chart,
            target.display_name,
            target_rolling,
            comp_target.display_name if comp_target else None,
            comp_rolling if comp_target else None,
            role_object_data,
        )

        file = discord.File(buf, filename="activity.png")

        paused_str = "\n\n*(Note: Activity tracking is currently paused in this server.)*" if not is_mod_on else ""

        if comp_target:
            msg = (
                f"Activity of <@{target.id}> and <@{comp_target.id}> over the last {window_days} days (UTC). "
                f"Each point is the points earned that day and the {guild_window} days before, the number tier "
                f"roles use.{paused_str}"
            )
        else:
            msg = (
                f"<@{target.id}>'s activity over the last {window_days} days (UTC). Each point is the points earned "
                f"that day and the {guild_window} days before, the number tier roles use.{paused_str}"
            )

        embed = create_card(
            title="📈 Activity Progression Graph",
            description=msg,
            image_url="attachment://activity.png",
            color=COLOR_DEFAULT,
        )
        await interaction.followup.send(file=file, embed=embed)

    @app_commands.command(name="setup", description="Set up activity points, reward roles and level-up posts")
    @command_cooldown(1, 3.0)
    @require_perm("activity", "activity setup")
    @require_bot_in_guild()
    async def activity_setup_cmd(self, interaction: discord.Interaction) -> None:
        """Open the activity setup panel (public; results are sent ephemerally)."""
        from cogs.server.activity_ui import ActivitySetupPanel
        from utils.modules.panel import send_result

        if not interaction.guild:
            await send_result(interaction, "Run this in a server.", ok=False)
            return
        if not self.bot.db_manager:
            await send_result(interaction, "The database is unavailable right now. Try again in a moment.", ok=False)
            return
        panel = await ActivitySetupPanel.open(interaction, self.bot)
        activity_cache.set_guild_settings(interaction.guild.id, panel.cfg)

async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Activity(bot))
