import asyncio
import json
import logging
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.activity_cache import activity_cache
from utils.db import DatabaseManager

import hyperparams
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.ui import (
    COLOR_DEFAULT,
    EMOJI_GIFT,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    ModernV2LayoutView,
    create_v2_card_view,
    get_random_giveaway_color,
)

logger = logging.getLogger("dexel.giveaway")

def parse_duration(duration_str: str) -> Optional[timedelta]:
    """Parse time string like '10m', '2h', '1d', '1h30m', '+30m', '-15m' into timedelta."""
    clean_str = duration_str.strip()
    is_negative = clean_str.startswith("-")
    if clean_str.startswith("+") or clean_str.startswith("-"):
        clean_str = clean_str[1:]

    pattern = re.compile(
        r"^(?:(\d+)\s*d)?\s*,?\s*(?:(\d+)\s*h)?\s*,?\s*(?:(\d+)\s*m)?\s*,?\s*(?:(\d+)\s*s)?$",
        re.IGNORECASE,
    )
    match = pattern.match(clean_str.strip())
    if not match or not any(match.groups()):
        return None
    days, hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    total_seconds = days * 86400 + hours * 3600 + minutes * 60 + seconds
    if total_seconds <= 0:
        return None

    if is_negative:
        total_seconds = -total_seconds
    return timedelta(seconds=total_seconds)


def format_duration(td: timedelta) -> str:
    """Formats a timedelta into human readable format like '1d 12h 30m'."""
    total_seconds = int(td.total_seconds())
    if total_seconds <= 0:
        return "0s"
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    if seconds > 0 and not parts:
        parts.append(f"{seconds}s")
    return " ".join(parts) or "0s"


def render_progress_bar(pct: float, length: int = 10) -> str:
    """Renders a clean unicode progress bar like [██████░░░░] 60%."""
    clamped_pct = max(0.0, min(1.0, pct))
    filled_len = int(round(length * clamped_pct))
    bar = "█" * filled_len + "░" * (length - filled_len)
    return f"`[{bar}]` **{int(clamped_pct * 100)}%**"


def calculate_win_probability(user_tickets: int, total_tickets: int, winners_count: int) -> Tuple[float, float]:
    """
    Calculates the exact without-replacement win probability and ratio for a given ticket holder.
    Returns (percentage_float, ratio_one_in_x).
    """
    if total_tickets <= 0 or user_tickets <= 0 or winners_count <= 0:
        return 0.0, 0.0

    p_loss = 1.0
    for i in range(winners_count):
        num = max(0, total_tickets - user_tickets - i)
        den = max(1, total_tickets - i)
        p_loss *= (num / den)

    p_win = max(0.0, min(1.0, 1.0 - p_loss))
    pct = round(p_win * 100.0, 1)
    ratio = round(1.0 / p_win, 1) if p_win > 0 else 0.0
    return pct, ratio


def build_dm_entry_embed(
    giveaway: dict,
    guild_name: str,
    tickets: int,
    mult_info: str,
    total_tickets: int,
    total_entrants: int,
    pct: float,
    ratio: float,
) -> discord.Embed:
    """Builds a rich, modern giveaway passport and receipt embed for DM delivery."""
    prize = giveaway["prize"]
    channel_id = giveaway["channel_id"]
    giveaway_id = giveaway.get("giveaway_id", "N/A")
    giveaway_type = giveaway.get("giveaway_type", "standard")
    ends_at = giveaway.get("ends_at")

    format_desc = "Split or Steal (2 Finalists, Game Theory)" if giveaway_type == "split_or_steal" else f"{giveaway.get('winner_count', 1)} Winner(s)"
    ends_str = f"<t:{int(ends_at.timestamp())}:F> (<t:{int(ends_at.timestamp())}:R>)" if isinstance(ends_at, datetime) else "Ongoing"

    dm_embed = discord.Embed(
        title=f"Giveaway Entry Confirmed • {prize}",
        description=(
            f"You have successfully entered the giveaway for **{prize}** in **{guild_name}**!\n\n"
            f"Here is your official entry receipt and ticket breakdown:"
        ),
        color=COLOR_DEFAULT,
    )
    dm_embed.add_field(name="Prize", value=f"**{prize}**", inline=True)
    dm_embed.add_field(name="Server & Channel", value=f"**{guild_name}** (<#{channel_id}>)", inline=True)
    dm_embed.add_field(name="Format", value=f"**{format_desc}**", inline=True)
    dm_embed.add_field(name="Your Tickets", value=f"**{tickets} ticket(s)**\n*{mult_info}*", inline=False)
    dm_embed.add_field(
        name="Live Estimated Odds",
        value=f"**{pct}%** (approx. 1 in {ratio if ratio > 0 else 'N/A'})\n*Total Pool: {total_tickets} tickets across {total_entrants} entrant(s)*",
        inline=False,
    )
    dm_embed.add_field(name="Giveaway Ends", value=ends_str, inline=False)
    dm_embed.set_footer(text=f"Giveaway ID: {giveaway_id} • Dexel Giveaways • Click 'Leave Giveaway' below to withdraw anytime.")
    return dm_embed


def build_giveaway_container(
    giveaway: dict,
    entry_count: int,
    is_ended: bool = False,
    winners: Optional[List[int]] = None,
) -> discord.ui.Container:
    """Constructs a clean, modern Discord Components V2 Container for a giveaway."""
    prize = giveaway["prize"]
    host_id = giveaway["host_id"]
    winner_count = giveaway.get("winner_count", 1)
    ends_at = giveaway.get("ends_at")
    status = giveaway.get("status", "active")
    giveaway_type = giveaway.get("giveaway_type", "standard")
    max_participants = giveaway.get("max_participants")
    min_points = giveaway.get("min_points", 0)
    required_role_id = giveaway.get("required_role_id")
    blocked_role_id = giveaway.get("blocked_role_id")
    min_account_age = giveaway.get("min_account_age", 0)
    min_server_age = giveaway.get("min_server_age", 0)
    decision_deadline = giveaway.get("decision_deadline")

    # Parse JSON fields if raw strings
    ticket_mults = giveaway.get("ticket_multipliers") or {}
    if isinstance(ticket_mults, str):
        try:
            ticket_mults = json.loads(ticket_mults)
        except Exception:
            ticket_mults = {}

    custom_rules = giveaway.get("custom_rules") or []
    if isinstance(custom_rules, str):
        try:
            custom_rules = json.loads(custom_rules)
        except Exception:
            custom_rules = []

    if winners is None:
        raw_w = giveaway.get("winners") or []
        if isinstance(raw_w, str):
            try:
                winners = json.loads(raw_w)
            except Exception:
                winners = []
        elif isinstance(raw_w, list):
            winners = raw_w
        else:
            winners = []

    now = datetime.now(timezone.utc)
    if isinstance(ends_at, datetime):
        ts = int(ends_at.timestamp())
    else:
        ts = int(now.timestamp())

    # Accent color
    color_val = giveaway.get("color")
    if color_val is not None:
        accent_color = discord.Color(color_val)
    else:
        accent_color = get_random_giveaway_color(giveaway.get("giveaway_id"))

    # Title text (clean, punchy, no repeated prize in title)
    if is_ended or status in ("ended", "cancelled"):
        if status == "cancelled":
            title_text = "### 🚫 Giveaway Cancelled"
        else:
            title_text = f"### {EMOJI_GIFT} Giveaway Ended"
    elif status == "decision_pending":
        title_text = f"### {EMOJI_GIFT} Split or Steal — Finalists Deciding"
    elif status == "decision_expired":
        title_text = "### ⏰ Split or Steal — Decision Expired"
    elif status == "paused":
        title_text = "### ⏸️ Giveaway Paused"
    else:
        if giveaway_type == "split_or_steal":
            title_text = f"### {EMOJI_GIFT} Split or Steal Giveaway"
        else:
            title_text = f"### {EMOJI_GIFT} Giveaway"

    format_label = "Split or Steal (2 Finalists)" if giveaway_type == "split_or_steal" else f"{winner_count} Winner(s)"

    # Body lines - clear, easy on the eyes, no redundant "Details" heading
    body_lines = [f"**Prize:** {prize}"]

    info_items = [
        f"**Hosted By:** <@{host_id}>",
    ]

    if is_ended or status in ("ended", "cancelled"):
        info_items.append(f"**Ended:** <t:{ts}:R> (<t:{ts}:F>)")
        if winners and len(winners) > 0:
            winner_mentions = ", ".join(f"<@{w}>" for w in winners)
            info_items.append(f"**Winner(s):** {winner_mentions}")
        elif status == "cancelled":
            info_items.append("**Winner(s):** Cancelled by host")
        else:
            info_items.append("**Winner(s):** No eligible participants")
    elif status == "decision_pending":
        raw_finalists = giveaway.get("winners") or []
        if isinstance(raw_finalists, str):
            try:
                raw_finalists = json.loads(raw_finalists)
            except Exception:
                raw_finalists = []
        finalist_str = " & ".join(f"<@{f}>" for f in raw_finalists) if raw_finalists else "Finalists drawn"
        dead_ts = int(decision_deadline.timestamp()) if isinstance(decision_deadline, datetime) else ts
        info_items.append(f"**Finalists:** {finalist_str}")
        info_items.append(f"**Decision Deadline:** <t:{dead_ts}:R> (<t:{dead_ts}:F>)")
    elif status == "decision_expired":
        info_items.append("**Status:** Decision expired (Awaiting host reroll)")
    elif status == "paused":
        info_items.append(f"**Winners / Format:** {format_label}")
        if max_participants:
            info_items.append(f"**Participants:** {entry_count} / {max_participants} (Cap)")
        info_items.append("**Status:** Paused (Timer is frozen)")
    else:
        info_items.append(f"**Winners / Format:** {format_label}")
        if max_participants:
            info_items.append(f"**Participants:** {entry_count} / {max_participants} (Cap)")
        info_items.append(f"**Ends:** <t:{ts}:R> (<t:{ts}:F>)")

    for i, it in enumerate(info_items):
        prefix = EMOJI_REPLY if i == len(info_items) - 1 else EMOJI_REPLYCONT
        body_lines.append(f"{prefix} {it}")

    # Requirements block: ONLY show if real restrictions exist!
    req_items = []
    if required_role_id:
        req_items.append(f"**Required Role:** <@&{required_role_id}>")
    if blocked_role_id:
        req_items.append(f"**Blocked Role:** 🚫 <@&{blocked_role_id}>")
    if min_points > 0:
        req_items.append(f"**Activity Points:** `{min_points} pts` (Last 30 Days)")
    if min_account_age > 0:
        req_items.append(f"**Account Age:** `{min_account_age}+ days`")
    if min_server_age > 0:
        req_items.append(f"**Server Membership:** `{min_server_age}+ days`")
    if ticket_mults:
        mult_strs = [f"<@&{r_id}> ({m}x)" for r_id, m in ticket_mults.items()]
        req_items.append(f"**Multipliers:** {', '.join(mult_strs)}")

    if req_items:
        body_lines.append("\n**Requirements**")
        for i, item in enumerate(req_items):
            prefix = EMOJI_REPLY if i == len(req_items) - 1 else EMOJI_REPLYCONT
            body_lines.append(f"{prefix} {item}")

    # Split or Steal Game Theory rules
    if giveaway_type == "split_or_steal" and not is_ended and status == "active":
        gt_items = [
            "**Both Split:** 50% / 50% shared victory",
            "**Steal vs Split:** Stealer takes 100%, Splitter 0%",
            "**Both Steal:** Mutual loss, nobody wins",
        ]
        body_lines.append("\n**Game Theory Rules**")
        for i, it in enumerate(gt_items):
            prefix = EMOJI_REPLY if i == len(gt_items) - 1 else EMOJI_REPLYCONT
            body_lines.append(f"{prefix} {it}")

    # Custom rules
    if custom_rules:
        body_lines.append("\n**Instructions**")
        for idx, rule in enumerate(custom_rules[:5], 1):
            body_lines.append(f"{idx}. {rule}")

    giveaway_id = giveaway.get("giveaway_id", "N/A")

    container = discord.ui.Container(accent_color=accent_color)
    container.add_item(discord.ui.TextDisplay(title_text))
    container.add_item(discord.ui.TextDisplay("\n".join(body_lines)))
    container.add_item(discord.ui.Separator(visible=True))
    container.add_item(discord.ui.TextDisplay(f"-# Giveaway ID: {giveaway_id} • Dexel Giveaways"))
    return container


def build_giveaway_embed(
    giveaway: dict,
    entry_count: int,
    is_ended: bool = False,
    winners: Optional[List[int]] = None,
) -> discord.Embed:
    """Legacy compatibility helper returning an embed."""
    prize = giveaway.get("prize", "Giveaway")
    title = f"Giveaway • {prize}" if not is_ended else f"Giveaway Ended • {prize}"
    color_val = giveaway.get("color")
    color = discord.Color(color_val) if color_val is not None else get_random_giveaway_color(giveaway.get("giveaway_id"))
    giveaway_id = giveaway.get("giveaway_id", "N/A")
    embed = discord.Embed(title=title, color=color)
    embed.set_footer(text=f"Giveaway ID: {giveaway_id} • Dexel Giveaways")
    return embed


# ==========================================
# UI Views & Modals
# ==========================================

class ParticipantsPaginator(ModernV2LayoutView):
    """Ephemeral paginated list of participants and their ticket weights using Components V2."""

    def __init__(
        self,
        entries: List[dict],
        author_id: int,
        accent_color: Optional[discord.Color] = None,
    ) -> None:
        super().__init__(timeout=300.0)
        self.entries = entries
        self.author_id = author_id
        self.accent_color = accent_color or COLOR_DEFAULT
        self.page = 0
        self.per_page = 10
        self.max_pages = max(1, (len(entries) + self.per_page - 1) // self.per_page)
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.accent_color)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_GIFT} Participants ({len(self.entries)} total)"))

        if not self.entries:
            container.add_item(discord.ui.TextDisplay("No participants have entered yet."))
        else:
            start = self.page * self.per_page
            end = start + self.per_page
            page_entries = self.entries[start:end]

            lines = []
            for idx, entry in enumerate(page_entries, start=start + 1):
                uid = entry["user_id"]
                t_count = entry.get("ticket_count", 1)
                lines.append(f"`{idx}.` <@{uid}> — **{t_count} ticket(s)**")

            container.add_item(discord.ui.TextDisplay("\n".join(lines)))

        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        prev_btn = discord.ui.Button(label="Previous", style=discord.ButtonStyle.secondary, disabled=(self.page <= 0))
        prev_btn.callback = self.prev_page
        row.add_item(prev_btn)

        page_btn = discord.ui.Button(label=f"{self.page + 1}/{self.max_pages}", style=discord.ButtonStyle.secondary, disabled=True)
        row.add_item(page_btn)

        next_btn = discord.ui.Button(label="Next", style=discord.ButtonStyle.secondary, disabled=(self.page >= self.max_pages - 1))
        next_btn.callback = self.next_page
        row.add_item(next_btn)

        container.add_item(row)
        container.add_item(discord.ui.TextDisplay(f"-# Page {self.page + 1} of {self.max_pages} • Dexel Giveaways"))
        self.add_item(container)

    async def prev_page(self, interaction: discord.Interaction) -> None:
        if self.page > 0:
            self.page -= 1
            self._build_layout()
            await interaction.response.edit_message(view=self)
        else:
            await interaction.response.defer()

    async def next_page(self, interaction: discord.Interaction) -> None:
        if self.page < self.max_pages - 1:
            self.page += 1
            self._build_layout()
            await interaction.response.edit_message(view=self)
        else:
            await interaction.response.defer()


class ConfirmLeaveView(ModernV2LayoutView):
    """Ephemeral confirmation view allowing users to withdraw from a giveaway."""

    def __init__(
        self,
        giveaway_id: int,
        user_id: int,
        parent_view: Optional["GiveawayView"],
        main_message: Optional[discord.Message],
        accent_color: Optional[discord.Color] = None,
    ) -> None:
        super().__init__(timeout=300.0)
        self.giveaway_id = giveaway_id
        self.user_id = user_id
        self.parent_view = parent_view
        self.main_message = main_message
        self.accent_color = accent_color or COLOR_DEFAULT
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.accent_color)
        container.add_item(discord.ui.TextDisplay("### Confirm Withdrawal"))
        container.add_item(discord.ui.TextDisplay("Are you sure you want to withdraw your entry from this giveaway?"))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        leave_btn = discord.ui.Button(label="Leave Giveaway", style=discord.ButtonStyle.danger)
        leave_btn.callback = self.confirm_leave
        row.add_item(leave_btn)

        container.add_item(row)
        container.add_item(discord.ui.TextDisplay("-# Dexel Giveaways"))
        self.add_item(container)

    async def confirm_leave(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        bot = interaction.client
        db: DatabaseManager = getattr(bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        removed = await db.remove_giveaway_entry(self.giveaway_id, self.user_id)
        if removed:
            new_count = await db.get_giveaway_entry_count(self.giveaway_id)
            giveaway = await db.get_giveaway(self.giveaway_id)
            if self.parent_view:
                self.parent_view.update_buttons(new_count, giveaway=dict(giveaway) if giveaway else None)

            if giveaway and self.main_message:
                view = GiveawayView(
                    self.giveaway_id,
                    new_count,
                    is_paused=(giveaway.get("status") == "paused"),
                    giveaway=dict(giveaway),
                )
                try:
                    await self.main_message.edit(embed=None, view=view)
                except Exception as e:
                    logger.warning(f"Could not edit message on leave: {e}")

            left_view = create_v2_card_view(
                "Giveaway Left",
                "You have successfully withdrawn your entry from the giveaway.",
                accent_color=self.accent_color,
            )
            await interaction.edit_original_response(view=left_view)
        else:
            await interaction.followup.send("You are no longer in this giveaway.", ephemeral=True)


class GiveawayDMEntryView(ModernV2LayoutView):
    """Components V2 Interactive view attached to the DM confirmation sent to the entrant."""

    def __init__(
        self,
        giveaway_id: int,
        user_id: int,
        prize: str = "Prize",
        guild_name: str = "Server",
        channel_id: Optional[int] = None,
        format_desc: str = "1 Winner(s)",
        tickets: int = 1,
        mult_info: str = "Base Entry",
        pct: float = 0.0,
        ratio: float = 0.0,
        total_tickets: int = 1,
        total_entrants: int = 1,
        ends_str: str = "Ongoing",
        accent_color: Optional[discord.Color] = None,
    ) -> None:
        super().__init__(timeout=None)
        self.giveaway_id = giveaway_id
        self.user_id = user_id
        self.prize = prize
        self.guild_name = guild_name
        self.channel_id = channel_id
        self.format_desc = format_desc
        self.tickets = tickets
        self.mult_info = mult_info
        self.pct = pct
        self.ratio = ratio
        self.total_tickets = total_tickets
        self.total_entrants = total_entrants
        self.ends_str = ends_str
        self.accent_color = accent_color or COLOR_DEFAULT
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.accent_color)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_GIFT} Giveaway Entry Confirmed"))
        container.add_item(
            discord.ui.TextDisplay(
                f"You have successfully entered the giveaway for **{self.prize}** in **{self.guild_name}**!\n\n"
                "Here is your official entry receipt and ticket breakdown:"
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        ch_str = f"<#{self.channel_id}>" if self.channel_id else "Server Channel"
        info_items = [
            f"**Prize:** {self.prize}",
            f"**Server & Channel:** **{self.guild_name}** ({ch_str})",
            f"**Format:** {self.format_desc}",
            f"**Your Tickets:** **{self.tickets} ticket(s)** ({self.mult_info})",
            f"**Live Estimated Odds:** **{self.pct}%** (approx. 1 in {self.ratio if self.ratio > 0 else 'N/A'})\n*(Total Pool: {self.total_tickets} tickets across {self.total_entrants} entrant(s))*",
            f"**Ends:** {self.ends_str}",
        ]
        lines = []
        for i, it in enumerate(info_items):
            prefix = EMOJI_REPLY if i == len(info_items) - 1 else EMOJI_REPLYCONT
            lines.append(f"{prefix} {it}")

        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        leave_btn = discord.ui.Button(
            label="Leave Giveaway",
            style=discord.ButtonStyle.danger,
            custom_id=f"gaw:dm_leave:{self.giveaway_id}:{self.user_id}",
        )
        leave_btn.callback = self.leave_callback
        row.add_item(leave_btn)

        container.add_item(row)
        container.add_item(discord.ui.TextDisplay(f"-# Giveaway ID: {self.giveaway_id} • Dexel Giveaways • Click 'Leave Giveaway' to withdraw anytime."))
        self.add_item(container)

    async def leave_callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        bot = interaction.client
        db: DatabaseManager = getattr(bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        removed = await db.remove_giveaway_entry(self.giveaway_id, self.user_id)
        if removed:
            left_view = create_v2_card_view(
                "Withdrawn from Giveaway",
                "You have successfully left this giveaway. Your entry has been removed from the pool.",
                accent_color=self.accent_color,
            )
            await interaction.edit_original_response(view=left_view)
            giveaway = await db.get_giveaway(self.giveaway_id)
            if giveaway:
                guild = bot.get_guild(giveaway["guild_id"])
                channel = guild.get_channel(giveaway["channel_id"]) if guild else None
                if channel:
                    try:
                        msg = await channel.fetch_message(giveaway["message_id"])
                        new_count = await db.get_giveaway_entry_count(self.giveaway_id)
                        view = GiveawayView(
                            self.giveaway_id,
                            new_count,
                            is_paused=(giveaway.get("status") == "paused"),
                            giveaway=dict(giveaway),
                        )
                        await msg.edit(embed=None, view=view)
                    except Exception:
                        pass
        else:
            await interaction.followup.send("You are no longer in this giveaway.", ephemeral=True)


class GiveawayEntryResultView(ModernV2LayoutView):
    """Components V2 Ephemeral response view displayed upon first-time entry."""

    def __init__(
        self,
        giveaway_id: int,
        user_id: int,
        prize: str,
        tickets: int,
        mult_info: str,
        pct: float,
        ratio: float,
        projected_tickets: int,
        new_count: int,
        parent_view: "GiveawayView",
        main_message: discord.Message,
        accent_color: Optional[discord.Color] = None,
    ) -> None:
        super().__init__(timeout=300.0)
        self.giveaway_id = giveaway_id
        self.user_id = user_id
        self.prize = prize
        self.tickets = tickets
        self.mult_info = mult_info
        self.pct = pct
        self.ratio = ratio
        self.projected_tickets = projected_tickets
        self.new_count = new_count
        self.parent_view = parent_view
        self.main_message = main_message
        self.accent_color = accent_color or COLOR_DEFAULT
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.accent_color)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_GIFT} Entry Confirmed • {self.prize}"))
        container.add_item(
            discord.ui.TextDisplay(
                "You are officially entered into this giveaway! An official receipt with your live odds and ticket breakdown has been sent to your DMs."
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        info_items = [
            f"**Tickets Assigned:** **{self.tickets} ticket(s)** ({self.mult_info})",
            f"**Live Odds:** **{self.pct}%** (approx. 1 in {self.ratio if self.ratio > 0 else 'N/A'})\n*(Total Pool: {self.projected_tickets} tickets across {self.new_count} entrant(s))*",
        ]
        lines = []
        for i, it in enumerate(info_items):
            prefix = EMOJI_REPLY if i == len(info_items) - 1 else EMOJI_REPLYCONT
            lines.append(f"{prefix} {it}")

        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        odds_btn = discord.ui.Button(label="View My Odds", style=discord.ButtonStyle.secondary)
        odds_btn.callback = self.view_odds_callback
        row.add_item(odds_btn)

        leave_btn = discord.ui.Button(label="Leave Giveaway", style=discord.ButtonStyle.danger)
        leave_btn.callback = self.leave_callback
        row.add_item(leave_btn)

        container.add_item(row)
        container.add_item(discord.ui.TextDisplay(f"-# Giveaway ID: {self.giveaway_id} • Dexel Giveaways"))
        self.add_item(container)

    async def view_odds_callback(self, interaction: discord.Interaction) -> None:
        await self.parent_view.render_odds_panel(interaction)

    async def leave_callback(self, interaction: discord.Interaction) -> None:
        confirm_view = ConfirmLeaveView(
            self.giveaway_id,
            self.user_id,
            self.parent_view,
            self.main_message,
            accent_color=self.accent_color,
        )
        await interaction.response.edit_message(view=confirm_view)


class GiveawayAlreadyEnteredView(ModernV2LayoutView):
    """Components V2 Ephemeral view shown when an entered user clicks Enter again."""

    def __init__(
        self,
        giveaway_id: int,
        user_id: int,
        ticket_count: int,
        parent_view: "GiveawayView",
        main_message: discord.Message,
        accent_color: Optional[discord.Color] = None,
    ) -> None:
        super().__init__(timeout=300.0)
        self.giveaway_id = giveaway_id
        self.user_id = user_id
        self.ticket_count = ticket_count
        self.parent_view = parent_view
        self.main_message = main_message
        self.accent_color = accent_color or COLOR_DEFAULT
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.accent_color)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_GIFT} Already Entered"))

        items = [
            f"**Current Entries:** **{self.ticket_count} ticket(s)**",
            "Click **View My Odds** below for live win probabilities and ticket multipliers.",
            "Earned new roles? Click **View My Odds** ➔ **Re-enter Giveaway** to refresh.",
            "Click **Leave Giveaway** anytime to withdraw from the pool.",
        ]
        lines = []
        for i, it in enumerate(items):
            prefix = EMOJI_REPLY if i == len(items) - 1 else EMOJI_REPLYCONT
            lines.append(f"{prefix} {it}")

        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        odds_btn = discord.ui.Button(label="View My Odds", style=discord.ButtonStyle.secondary)
        odds_btn.callback = self.view_odds_callback
        row.add_item(odds_btn)

        leave_btn = discord.ui.Button(label="Leave Giveaway", style=discord.ButtonStyle.danger)
        leave_btn.callback = self.leave_callback
        row.add_item(leave_btn)

        container.add_item(row)
        container.add_item(discord.ui.TextDisplay(f"-# Giveaway ID: {self.giveaway_id} • Dexel Giveaways"))
        self.add_item(container)

    async def view_odds_callback(self, interaction: discord.Interaction) -> None:
        await self.parent_view.render_odds_panel(interaction)

    async def leave_callback(self, interaction: discord.Interaction) -> None:
        confirm_view = ConfirmLeaveView(
            self.giveaway_id,
            self.user_id,
            self.parent_view,
            self.main_message,
            accent_color=self.accent_color,
        )
        await interaction.response.edit_message(view=confirm_view)


class GiveawayOddsView(ModernV2LayoutView):
    """Components V2 Ephemeral view providing a rich odds passport with a Re-enter recalculate button."""

    def __init__(
        self,
        giveaway_id: int,
        user_id: int,
        title_text: str,
        desc_text: str,
        body_text: str,
        parent_view: "GiveawayView",
        main_message: discord.Message,
        is_entered: bool = True,
        accent_color: Optional[discord.Color] = None,
    ) -> None:
        super().__init__(timeout=300.0)
        self.giveaway_id = giveaway_id
        self.user_id = user_id
        self.title_text = title_text
        self.desc_text = desc_text
        self.body_text = body_text
        self.parent_view = parent_view
        self.main_message = main_message
        self.is_entered = is_entered
        self.accent_color = accent_color or COLOR_DEFAULT
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.accent_color)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_GIFT} {self.title_text}"))
        container.add_item(discord.ui.TextDisplay(self.desc_text))
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay(self.body_text))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        if self.is_entered:
            re_enter_btn = discord.ui.Button(label="Re-enter Giveaway", style=discord.ButtonStyle.primary)
            re_enter_btn.callback = self.re_enter_callback
            row.add_item(re_enter_btn)

            leave_btn = discord.ui.Button(label="Leave Giveaway", style=discord.ButtonStyle.danger)
            leave_btn.callback = self.leave_callback
            row.add_item(leave_btn)
        else:
            enter_now_btn = discord.ui.Button(label="Enter Giveaway", style=discord.ButtonStyle.success)
            enter_now_btn.callback = self.enter_now_callback
            row.add_item(enter_now_btn)

        container.add_item(row)
        container.add_item(discord.ui.TextDisplay(f"-# Giveaway ID: {self.giveaway_id} • Dexel Giveaways"))
        self.add_item(container)

    async def re_enter_callback(self, interaction: discord.Interaction) -> None:
        """Re-evaluates the user's current roles and points, updating their tickets and live odds."""
        await interaction.response.defer(ephemeral=True)
        bot = interaction.client
        db: DatabaseManager = getattr(bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        guild = interaction.guild
        user = interaction.user
        giveaway = await db.get_giveaway(self.giveaway_id)
        if not giveaway or giveaway["status"] != "active":
            await interaction.followup.send("This giveaway is no longer active.", ephemeral=True)
            return

        # Calculate Ticket Multiplier with updated roles
        tickets = 1
        ticket_mults_raw = giveaway.get("ticket_multipliers") or {}
        if isinstance(ticket_mults_raw, str):
            try:
                ticket_mults_raw = json.loads(ticket_mults_raw)
            except Exception:
                ticket_mults_raw = {}

        role_matches = []
        if ticket_mults_raw and hasattr(user, "roles"):
            for r in user.roles:
                str_r_id = str(r.id)
                if str_r_id in ticket_mults_raw:
                    val = int(ticket_mults_raw[str_r_id])
                    role_matches.append((r.name, val))
            if role_matches:
                tickets = min(10, max(1, max(v for _, v in role_matches)))

        # Update entry in DB
        await db.add_giveaway_entry(self.giveaway_id, user.id, ticket_count=tickets)

        # Refresh message embed
        new_count = await db.get_giveaway_entry_count(self.giveaway_id)
        self.parent_view.update_buttons(new_count, giveaway=dict(giveaway))
        try:
            await self.main_message.edit(embed=None, view=self.parent_view)
        except Exception:
            pass

        # Re-render updated odds layout
        entries_records = await db.get_giveaway_entries(self.giveaway_id)
        total_tickets = sum(r["ticket_count"] for r in entries_records)
        winner_count = giveaway["winner_count"]
        pct, ratio = calculate_win_probability(tickets, total_tickets, winner_count)

        mult_items = ["Base: `1 ticket`"]
        if role_matches:
            mult_items.extend(f"Role **{r_name}**: `{val}x multiplier`" for r_name, val in role_matches)
        else:
            mult_items.append("No active role multipliers matched.")

        mult_lines = []
        for i, it in enumerate(mult_items):
            prefix = EMOJI_REPLY if i == len(mult_items) - 1 else EMOJI_REPLYCONT
            mult_lines.append(f"{prefix} {it}")

        ends_at = giveaway.get("ends_at")
        ends_str = f"<t:{int(ends_at.timestamp())}:F> (<t:{int(ends_at.timestamp())}:R>)" if isinstance(ends_at, datetime) else "Ongoing"

        # Send updated DM receipt
        dm_view = GiveawayDMEntryView(
            giveaway_id=self.giveaway_id,
            user_id=user.id,
            prize=giveaway["prize"],
            guild_name=guild.name if guild else "the server",
            channel_id=giveaway.get("channel_id"),
            format_desc=f"{giveaway.get('winner_count', 1)} Winner(s)",
            tickets=tickets,
            mult_info="\n".join(mult_lines),
            pct=pct,
            ratio=ratio,
            total_tickets=total_tickets,
            total_entrants=new_count,
            ends_str=ends_str,
            accent_color=self.accent_color,
        )
        try:
            await user.send(view=dm_view)
        except (discord.Forbidden, discord.HTTPException):
            pass

        self.title_text = f"My Giveaway Passport • {giveaway['prize']}"
        self.desc_text = "Entry Re-evaluated & Successfully Updated! (Updated receipt sent to your DMs)"

        body_items = [
            f"**Your Tickets:** **{tickets}** ticket(s)",
            f"**Pool Total:** **{total_tickets}** tickets ({len(entries_records)} entrants)",
            f"**Estimated Win Chance:** **{pct}%** (approx. 1 in {ratio if ratio > 0 else 'N/A'})",
            f"**Multiplier Breakdown:**\n" + "\n".join(mult_lines),
        ]
        body_lines = []
        for i, it in enumerate(body_items):
            prefix = EMOJI_REPLY if i == len(body_items) - 1 else EMOJI_REPLYCONT
            body_lines.append(f"{prefix} {it}")

        self.body_text = "\n".join(body_lines)
        self._build_layout()
        await interaction.edit_original_response(view=self)

    async def leave_callback(self, interaction: discord.Interaction) -> None:
        confirm_view = ConfirmLeaveView(
            self.giveaway_id,
            self.user_id,
            self.parent_view,
            self.main_message,
            accent_color=self.accent_color,
        )
        await interaction.response.edit_message(view=confirm_view)

    async def enter_now_callback(self, interaction: discord.Interaction) -> None:
        await self.parent_view.process_entry(interaction)


class SplitOrStealDMView(ModernV2LayoutView):
    """Components V2 Interactive decision view sent to the 2 finalists in DMs."""

    def __init__(
        self,
        giveaway_id: int,
        user_id: int,
        cog: "Giveaway",
        prize: str = "Prize",
        guild_name: str = "the server",
        accent_color: Optional[discord.Color] = None,
    ) -> None:
        super().__init__(timeout=None)
        self.giveaway_id = giveaway_id
        self.user_id = user_id
        self.cog = cog
        self.prize = prize
        self.guild_name = guild_name
        self.accent_color = accent_color or COLOR_DEFAULT
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.accent_color)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_GIFT} Split or Steal — Final Decision"))
        container.add_item(
            discord.ui.TextDisplay(
                f"Congratulations on becoming a finalist for **{self.prize}** in **{self.guild_name}**!\n\n"
                "You must now make a secret strategic choice:"
            )
        )
        items = [
            "**Split (Cooperate)**: Share the prize if both split.",
            "**Steal (Betray)**: Take the entire prize if the other splits, but both lose if both steal!",
        ]
        lines = []
        for i, it in enumerate(items):
            prefix = EMOJI_REPLY if i == len(items) - 1 else EMOJI_REPLYCONT
            lines.append(f"{prefix} {it}")
        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        split_btn = discord.ui.Button(
            label="Split (Cooperate)",
            style=discord.ButtonStyle.success,
            custom_id=f"gaw:ss_split:{self.giveaway_id}:{self.user_id}",
        )
        split_btn.callback = self.split_callback
        row.add_item(split_btn)

        steal_btn = discord.ui.Button(
            label="Steal (Betray)",
            style=discord.ButtonStyle.danger,
            custom_id=f"gaw:ss_steal:{self.giveaway_id}:{self.user_id}",
        )
        steal_btn.callback = self.steal_callback
        row.add_item(steal_btn)

        container.add_item(row)
        container.add_item(discord.ui.TextDisplay(f"-# Giveaway ID: {self.giveaway_id} • Dexel Giveaways"))
        self.add_item(container)

    async def split_callback(self, interaction: discord.Interaction) -> None:
        await self.handle_decision(interaction, "split")

    async def steal_callback(self, interaction: discord.Interaction) -> None:
        await self.handle_decision(interaction, "steal")

    async def handle_decision(self, interaction: discord.Interaction, choice: str) -> None:
        await interaction.response.defer()
        bot = interaction.client
        db: DatabaseManager = getattr(bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        gaw = await db.get_giveaway(self.giveaway_id)
        if not gaw or gaw["status"] != "decision_pending":
            await interaction.followup.send("This Split or Steal decision round has already ended.", ephemeral=True)
            return

        # Record decision
        updated_data = await db.update_split_steal_decision(self.giveaway_id, self.user_id, choice)

        confirm_view = create_v2_card_view(
            title=f"Decision Locked In • {choice.upper()}",
            description=(
                f"You have chosen **{choice.upper()}**!\n\n"
                "Your choice is secret and securely locked. Awaiting the other finalist's decision.\n"
                "Once both choices are recorded (or the deadline expires), the outcome will be revealed here and in the server!"
            ),
            accent_color=self.accent_color,
        )

        for item in self.walk_components():
            if hasattr(item, "disabled"):
                item.disabled = True

        await interaction.edit_original_response(view=confirm_view)

        # Check if both finalists have made their choice
        finalists = gaw.get("winners") or []
        if isinstance(finalists, str):
            try:
                finalists = json.loads(finalists)
            except Exception:
                finalists = []

        if len(finalists) == 2 and all(str(f_id) in (updated_data or {}) for f_id in finalists):
            await self.cog.resolve_split_steal(self.giveaway_id)


class SplitOrStealRerollView(ModernV2LayoutView):
    """Components V2 View placed in the channel when a Split or Steal decision deadline expires."""

    def __init__(
        self,
        cog: "Giveaway",
        giveaway_id: int,
        host_id: int,
        accent_color: Optional[discord.Color] = None,
    ) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.giveaway_id = giveaway_id
        self.host_id = host_id
        self.accent_color = accent_color or COLOR_DEFAULT
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.accent_color)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_GIFT} Split or Steal — Finalists Expired"))
        container.add_item(discord.ui.TextDisplay("The decision window has expired. Click below to reroll new finalists."))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        reroll_btn = discord.ui.Button(
            label="Reroll Finalists",
            style=discord.ButtonStyle.primary,
            custom_id=f"gaw:ss_reroll:{self.giveaway_id}",
        )
        reroll_btn.callback = self.reroll_callback
        row.add_item(reroll_btn)

        container.add_item(row)
        container.add_item(discord.ui.TextDisplay(f"-# Giveaway ID: {self.giveaway_id} • Dexel Giveaways"))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        is_host = interaction.user.id == self.host_id
        perms = interaction.user.guild_permissions
        if is_host or perms.manage_events or perms.administrator:
            return True
        await interaction.response.send_message(
            "Only the giveaway host or server administrators can reroll finalists.", ephemeral=True
        )
        return False

    async def reroll_callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        for item in self.walk_components():
            if hasattr(item, "disabled"):
                item.disabled = True
        await interaction.edit_original_response(view=self)
        if interaction.guild:
            await self.cog.reroll_split_steal_finalists(self.giveaway_id, interaction.guild)


class GiveawayView(ModernV2LayoutView):
    """Persistent LayoutView for active/ended giveaways with native Components V2 Containers."""

    def __init__(
        self,
        giveaway_id: int,
        entry_count: int = 0,
        is_paused: bool = False,
        is_ended: bool = False,
        winners: Optional[List[int]] = None,
        giveaway: Optional[dict] = None,
    ):
        super().__init__(timeout=None)
        self.giveaway_id = giveaway_id
        self.entry_count = entry_count
        self.is_paused = is_paused
        self.is_ended = is_ended
        self.winners = winners
        self.giveaway = giveaway
        self._entering_users: set[int] = set()

        if giveaway and giveaway.get("color") is not None:
            self.accent_color = discord.Color(giveaway["color"])
        else:
            self.accent_color = get_random_giveaway_color(giveaway_id)

        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        gaw = self.giveaway or {
            "giveaway_id": self.giveaway_id,
            "prize": "Giveaway",
            "host_id": 0,
            "winner_count": 1,
            "status": "ended" if self.is_ended else ("paused" if self.is_paused else "active"),
            "ends_at": None,
            "color": self.accent_color.value,
        }

        container = build_giveaway_container(
            gaw,
            entry_count=self.entry_count,
            is_ended=self.is_ended,
            winners=self.winners,
        )

        row = discord.ui.ActionRow()

        if self.is_paused:
            enter_label = "⏸️ Paused"
            enter_disabled = True
            enter_style = discord.ButtonStyle.secondary
        elif self.is_ended:
            enter_label = "Giveaway Ended"
            enter_disabled = True
            enter_style = discord.ButtonStyle.secondary
        else:
            enter_label = "🎟️ Enter"
            enter_disabled = False
            enter_style = discord.ButtonStyle.success

        self.enter_btn = discord.ui.Button(
            label=enter_label,
            style=enter_style,
            custom_id=f"gaw:enter:{self.giveaway_id}",
            disabled=enter_disabled,
        )
        self.enter_btn.callback = self.enter_callback
        row.add_item(self.enter_btn)

        self.odds_btn = discord.ui.Button(
            label="View My Odds",
            style=discord.ButtonStyle.secondary,
            custom_id=f"gaw:odds:{self.giveaway_id}",
            disabled=self.is_ended,
        )
        self.odds_btn.callback = self.odds_callback
        row.add_item(self.odds_btn)

        self.participants_btn = discord.ui.Button(
            label=f"Participants ({self.entry_count})",
            style=discord.ButtonStyle.secondary,
            custom_id=f"gaw:participants:{self.giveaway_id}",
            disabled=False,
        )
        self.participants_btn.callback = self.participants_callback
        row.add_item(self.participants_btn)

        container.add_item(row)
        self.add_item(container)

    async def enter_callback(self, interaction: discord.Interaction) -> None:
        await self.process_entry(interaction)

    async def odds_callback(self, interaction: discord.Interaction) -> None:
        await self.render_odds_panel(interaction)

    async def participants_callback(self, interaction: discord.Interaction) -> None:
        await self.render_participants_panel(interaction)

    def update_buttons(
        self,
        new_count: int,
        is_paused: Optional[bool] = None,
        is_ended: Optional[bool] = None,
        giveaway: Optional[dict] = None,
    ) -> None:
        self.entry_count = new_count
        if is_paused is not None:
            self.is_paused = is_paused
        if is_ended is not None:
            self.is_ended = is_ended
        if giveaway is not None:
            self.giveaway = giveaway
            if giveaway.get("color") is not None:
                self.accent_color = discord.Color(giveaway["color"])
        self._build_layout()

    async def process_entry(self, interaction: discord.Interaction):
        """Validates DMs, checks entry gates, assigns tickets, and updates the giveaway."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        user = interaction.user
        if user.id in self._entering_users:
            return
        self._entering_users.add(user.id)
        try:
            await self._process_entry_impl(interaction)
        finally:
            self._entering_users.discard(user.id)

    async def _process_entry_impl(self, interaction: discord.Interaction):
        bot = interaction.client
        db: DatabaseManager = getattr(bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        guild = interaction.guild
        user = interaction.user

        giveaway, existing_entry = await asyncio.gather(
            db.get_giveaway(self.giveaway_id),
            db.get_user_giveaway_entry(self.giveaway_id, user.id),
        )

        if not giveaway:
            await interaction.followup.send("This giveaway could not be found.", ephemeral=True)
            return

        if giveaway["status"] == "paused":
            await interaction.followup.send("This giveaway is currently paused by the host.", ephemeral=True)
            return

        if giveaway["status"] != "active":
            await interaction.followup.send("This giveaway is no longer active.", ephemeral=True)
            return

        # Check if already entered -> Show already entered notice with options
        if existing_entry:
            view = GiveawayAlreadyEnteredView(
                giveaway_id=self.giveaway_id,
                user_id=user.id,
                ticket_count=existing_entry["ticket_count"],
                parent_view=self,
                main_message=interaction.message,
                accent_color=self.accent_color,
            )
            await interaction.followup.send(view=view, ephemeral=True)
            return

        # 1. Entry Gate Validations
        fails = []

        # Blocked / Restricted Role Gate
        blocked_role_id = giveaway.get("blocked_role_id")
        if blocked_role_id:
            user_role_ids = [r.id for r in getattr(user, "roles", [])]
            if blocked_role_id in user_role_ids:
                fails.append(f"**Restricted Role:** Members with <@&{blocked_role_id}> cannot enter this giveaway.")

        # Required Role Gate
        req_role_id = giveaway.get("required_role_id")
        if req_role_id:
            user_role_ids = [r.id for r in getattr(user, "roles", [])]
            if req_role_id not in user_role_ids:
                fails.append(f"**Role Required:** You must have the <@&{req_role_id}> role.")

        # Minimum Activity Points Gate
        min_points = giveaway.get("min_points", 0)
        if min_points > 0:
            user_points = activity_cache.get_user_total_points(guild.id, user.id, days=30)
            if user_points < min_points:
                fails.append(f"**Activity Points:** You have `{user_points:.1f} pts`, but `{min_points} pts` (last 30 days) is required.")

        # Minimum Account Age Gate
        min_acc_age = giveaway.get("min_account_age", 0)
        if min_acc_age > 0:
            now = datetime.now(timezone.utc)
            acc_age_days = (now - user.created_at).days
            if acc_age_days < min_acc_age:
                fails.append(f"**Account Age:** Your Discord account is `{acc_age_days} days` old, but must be at least `{min_acc_age} days` old.")

        # Minimum Server Join Age Gate
        min_srv_age = giveaway.get("min_server_age", 0)
        if min_srv_age > 0 and hasattr(user, "joined_at") and user.joined_at:
            now = datetime.now(timezone.utc)
            srv_age_days = (now - user.joined_at).days
            if srv_age_days < min_srv_age:
                fails.append(f"**Server Membership:** You joined `{srv_age_days} days` ago, but must be in the server for at least `{min_srv_age} days`.")

        if fails:
            fail_lines = []
            for i, it in enumerate(fails):
                prefix = EMOJI_REPLY if i == len(fails) - 1 else EMOJI_REPLYCONT
                fail_lines.append(f"{prefix} {it}")
            denied_view = create_v2_card_view(
                "Entry Denied",
                "You do not meet the required conditions for this giveaway:\n\n" + "\n".join(fail_lines),
                accent_color=self.accent_color,
            )
            await interaction.followup.send(view=denied_view, ephemeral=True)
            return

        # 2. Calculate Ticket Multiplier
        tickets = 1
        ticket_mults_raw = giveaway.get("ticket_multipliers") or {}
        if isinstance(ticket_mults_raw, str):
            try:
                ticket_mults_raw = json.loads(ticket_mults_raw)
            except Exception:
                ticket_mults_raw = {}

        matched_roles = []
        if ticket_mults_raw and hasattr(user, "roles"):
            for r in user.roles:
                str_r_id = str(r.id)
                if str_r_id in ticket_mults_raw:
                    val = int(ticket_mults_raw[str_r_id])
                    matched_roles.append((r.name, val))
            if matched_roles:
                tickets = min(10, max(1, max(v for _, v in matched_roles)))

        # 3. Calculate Projected Pool & Live Odds
        entries_records = await db.get_giveaway_entries(self.giveaway_id)
        current_total_tickets = sum(r["ticket_count"] for r in entries_records)
        projected_total_tickets = current_total_tickets + tickets
        projected_entrants = len(entries_records) + 1
        winner_count = giveaway["winner_count"]
        pct, ratio = calculate_win_probability(tickets, projected_total_tickets, winner_count)

        mult_info = "Base Entry: `1 ticket`"
        if matched_roles:
            mult_info += " + " + ", ".join(f"**{r_name}** (`{val}x`)" for r_name, val in matched_roles)

        # 4. Build and Send Rich DM Receipt with Leave Giveaway Option
        ends_at = giveaway.get("ends_at")
        ends_str = f"<t:{int(ends_at.timestamp())}:F> (<t:{int(ends_at.timestamp())}:R>)" if isinstance(ends_at, datetime) else "Ongoing"
        dm_view = GiveawayDMEntryView(
            giveaway_id=self.giveaway_id,
            user_id=user.id,
            prize=giveaway["prize"],
            guild_name=guild.name if guild else "the server",
            channel_id=giveaway.get("channel_id"),
            format_desc=f"{giveaway.get('winner_count', 1)} Winner(s)",
            tickets=tickets,
            mult_info=mult_info,
            pct=pct,
            ratio=ratio,
            total_tickets=projected_total_tickets,
            total_entrants=projected_entrants,
            ends_str=ends_str,
            accent_color=self.accent_color,
        )

        try:
            await user.send(view=dm_view)
        except (discord.Forbidden, discord.HTTPException):
            dm_blocked_view = create_v2_card_view(
                title="Entry Blocked — Direct Messages Disabled",
                description=(
                    "You must have **Direct Messages (DMs)** enabled from server members to enter this giveaway.\n"
                    "We need to be able to DM you your claim instructions and prize if you win!\n\n"
                    "**How to enable DMs:**\n"
                    "1. On Desktop: Right-click this server's icon ➔ **Privacy Settings** ➔ Turn ON **Direct Messages**\n"
                    "2. On Mobile: Tap the server name at the top ➔ **Privacy Settings** ➔ Turn ON **Direct Messages**\n"
                    "3. Once enabled, click **Enter** again!"
                ),
                accent_color=self.accent_color,
            )
            await interaction.followup.send(view=dm_blocked_view, ephemeral=True)
            return

        # 5. DM Succeeded -> Add Entry to Database
        await db.add_giveaway_entry(self.giveaway_id, user.id, ticket_count=tickets)
        new_count = await db.get_giveaway_entry_count(self.giveaway_id)
        self.update_buttons(new_count, giveaway=dict(giveaway))

        # Update Message View
        try:
            await interaction.message.edit(embed=None, view=self)
        except Exception:
            pass

        # 6. Send Rich Ephemeral Confirmation in Channel
        result_view = GiveawayEntryResultView(
            giveaway_id=self.giveaway_id,
            user_id=user.id,
            prize=giveaway["prize"],
            tickets=tickets,
            mult_info=mult_info,
            pct=pct,
            ratio=ratio,
            projected_tickets=projected_total_tickets,
            new_count=new_count,
            parent_view=self,
            main_message=interaction.message,
            accent_color=self.accent_color,
        )
        await interaction.followup.send(view=result_view, ephemeral=True)

        # Check Participant Cap Auto-Termination
        max_parts = giveaway.get("max_participants")
        if max_parts and new_count >= max_parts:
            cog = bot.get_cog("giveaway")
            if cog:
                bot.loop.create_task(cog.conclude_giveaway(self.giveaway_id))

    async def render_odds_panel(self, interaction: discord.Interaction):
        """Builds and renders the full Odds Passport modal / ephemeral message with Re-enter & Leave buttons."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        bot = interaction.client
        db: DatabaseManager = getattr(bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        guild = interaction.guild
        user = interaction.user

        giveaway, user_entry, entries_records = await asyncio.gather(
            db.get_giveaway(self.giveaway_id),
            db.get_user_giveaway_entry(self.giveaway_id, user.id),
            db.get_giveaway_entries(self.giveaway_id),
        )

        if not giveaway:
            await interaction.followup.send("Giveaway not found.", ephemeral=True)
            return

        total_tickets = sum(r["ticket_count"] for r in entries_records)
        winner_count = giveaway["winner_count"]
        prize = giveaway["prize"]

        ticket_mults_raw = giveaway.get("ticket_multipliers") or {}
        if isinstance(ticket_mults_raw, str):
            try:
                ticket_mults_raw = json.loads(ticket_mults_raw)
            except Exception:
                ticket_mults_raw = {}

        if user_entry:
            user_tickets = user_entry["ticket_count"]
            pct, ratio = calculate_win_probability(user_tickets, total_tickets, winner_count)

            matched_roles = []
            if ticket_mults_raw and hasattr(user, "roles"):
                for r in user.roles:
                    str_r_id = str(r.id)
                    if str_r_id in ticket_mults_raw:
                        matched_roles.append((r.name, int(ticket_mults_raw[str_r_id])))

            mult_items = ["Base: `1 ticket`"]
            if matched_roles:
                mult_items.extend(f"Role **{r_name}**: `{val}x multiplier`" for r_name, val in matched_roles)
            else:
                mult_items.append("No active role multipliers matched.")

            mult_lines = []
            for i, it in enumerate(mult_items):
                prefix = EMOJI_REPLY if i == len(mult_items) - 1 else EMOJI_REPLYCONT
                mult_lines.append(f"{prefix} {it}")

            body_items = [
                f"**Your Tickets:** **{user_tickets}** ticket(s)",
                f"**Pool Total:** **{total_tickets}** tickets ({len(entries_records)} entrants)",
                f"**Estimated Win Chance:** **{pct}%** (approx. 1 in {ratio if ratio > 0 else 'N/A'})",
                f"**Multiplier Breakdown:**\n" + "\n".join(mult_lines),
            ]
            body_lines = []
            for i, it in enumerate(body_items):
                prefix = EMOJI_REPLY if i == len(body_items) - 1 else EMOJI_REPLYCONT
                body_lines.append(f"{prefix} {it}")

            view = GiveawayOddsView(
                giveaway_id=self.giveaway_id,
                user_id=user.id,
                title_text=f"My Giveaway Passport • {prize}",
                desc_text="Here is your detailed standing in this giveaway:",
                body_text="\n".join(body_lines),
                parent_view=self,
                main_message=interaction.message,
                is_entered=True,
                accent_color=self.accent_color,
            )
            await interaction.followup.send(view=view, ephemeral=True)
        else:
            # User is not entered yet - evaluate potential entry and eligibility
            checks = []
            eligible = True

            # Blocked role
            blocked_role_id = giveaway.get("blocked_role_id")
            if blocked_role_id:
                user_role_ids = [r.id for r in getattr(user, "roles", [])]
                if blocked_role_id in user_role_ids:
                    checks.append(f"**Restricted Role:** You hold <@&{blocked_role_id}>.")
                    eligible = False
                else:
                    checks.append("**Restricted Role:** Not restricted.")

            # Required role
            req_role_id = giveaway.get("required_role_id")
            if req_role_id:
                user_role_ids = [r.id for r in getattr(user, "roles", [])]
                if req_role_id not in user_role_ids:
                    checks.append(f"**Required Role:** Missing <@&{req_role_id}>.")
                    eligible = False
                else:
                    checks.append(f"**Required Role:** Held <@&{req_role_id}>.")

            # Points
            min_points = giveaway.get("min_points", 0)
            if min_points > 0:
                user_points = activity_cache.get_user_total_points(guild.id, user.id, days=30)
                if user_points < min_points:
                    checks.append(f"**Activity Points:** `{user_points:.1f}/{min_points} pts`.")
                    eligible = False
                else:
                    checks.append(f"**Activity Points:** `{user_points:.1f}/{min_points} pts`.")

            # Account age
            min_acc_age = giveaway.get("min_account_age", 0)
            if min_acc_age > 0:
                now = datetime.now(timezone.utc)
                acc_days = (now - user.created_at).days
                if acc_days < min_acc_age:
                    checks.append(f"**Account Age:** `{acc_days}/{min_acc_age} days`.")
                    eligible = False
                else:
                    checks.append(f"**Account Age:** `{acc_days}/{min_acc_age} days`.")

            # Server age
            min_srv_age = giveaway.get("min_server_age", 0)
            if min_srv_age > 0 and hasattr(user, "joined_at") and user.joined_at:
                now = datetime.now(timezone.utc)
                srv_days = (now - user.joined_at).days
                if srv_days < min_srv_age:
                    checks.append(f"**Server Membership:** `{srv_days}/{min_srv_age} days`.")
                    eligible = False
                else:
                    checks.append(f"**Server Membership:** `{srv_days}/{min_srv_age} days`.")

            potential_tickets = 1
            if ticket_mults_raw and hasattr(user, "roles"):
                role_mults = [int(ticket_mults_raw[str(r.id)]) for r in user.roles if str(r.id) in ticket_mults_raw]
                if role_mults:
                    potential_tickets = min(10, max(1, max(role_mults)))

            projected_pool = total_tickets + potential_tickets
            pct, ratio = calculate_win_probability(potential_tickets, projected_pool, winner_count)

            status_msg = "**You meet all requirements! Click '🎟️ Enter Giveaway' below to join!**" if eligible else "**You do not currently meet the requirements to enter.**"

            check_lines = []
            if checks:
                for i, it in enumerate(checks):
                    prefix = EMOJI_REPLY if i == len(checks) - 1 else EMOJI_REPLYCONT
                    check_lines.append(f"{prefix} {it}")
            else:
                check_lines.append(f"{EMOJI_REPLY} Open to all server members!")

            body_items = [
                f"**Eligibility Checklist:**\n" + "\n".join(check_lines),
                f"**Projected Standing Upon Entry:**\n{EMOJI_REPLYCONT} Potential Tickets: **{potential_tickets} ticket(s)**\n{EMOJI_REPLY} Projected Odds: **~{pct}%** (approx. 1 in {ratio if ratio > 0 else 'N/A'})",
                f"**Status:** {status_msg}",
            ]

            view = GiveawayOddsView(
                giveaway_id=self.giveaway_id,
                user_id=user.id,
                title_text=f"Odds & Eligibility • {prize}",
                desc_text="You have not entered this giveaway yet. Here is your eligibility status:",
                body_text="\n\n".join(body_items),
                parent_view=self,
                main_message=interaction.message,
                is_entered=False,
                accent_color=self.accent_color,
            )
            await interaction.followup.send(view=view, ephemeral=True)

    async def render_participants_panel(self, interaction: discord.Interaction):
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        bot = interaction.client
        db: DatabaseManager = getattr(bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        entries_records = await db.get_giveaway_entries(self.giveaway_id)
        entries = [dict(r) for r in entries_records]

        paginator = ParticipantsPaginator(entries, interaction.user.id, accent_color=self.accent_color)
        await interaction.followup.send(view=paginator, ephemeral=True)


# ==========================================
# Step-by-Step Interactive Creation Wizard
# ==========================================

class GiveawayRequirementsModal(discord.ui.Modal, title="Set Entry Requirements"):
    min_points = discord.ui.TextInput(
        label="Min Activity Points (30 Days)",
        placeholder="0 for none, e.g. 50",
        required=False,
        max_length=6,
    )
    min_account_age = discord.ui.TextInput(
        label="Min Account Age (Days)",
        placeholder="0 for none, e.g. 7",
        required=False,
        max_length=5,
    )
    min_server_age = discord.ui.TextInput(
        label="Min Server Membership (Days)",
        placeholder="0 for none, e.g. 3",
        required=False,
        max_length=5,
    )
    custom_rules = discord.ui.TextInput(
        label="Custom Rules / Instructions (Optional)",
        placeholder="e.g. Join the voice channel, Must have active avatar",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
    )

    def __init__(self, setup_view: "GiveawaySetupView"):
        super().__init__()
        self.setup_view = setup_view
        if self.setup_view.min_points > 0:
            self.min_points.default = str(self.setup_view.min_points)
        if self.setup_view.min_account_age > 0:
            self.min_account_age.default = str(self.setup_view.min_account_age)
        if self.setup_view.min_server_age > 0:
            self.min_server_age.default = str(self.setup_view.min_server_age)
        if self.setup_view.custom_rules:
            self.custom_rules.default = "\n".join(self.setup_view.custom_rules)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            self.setup_view.min_points = max(0, int(self.min_points.value.strip())) if self.min_points.value.strip() else 0
        except ValueError:
            self.setup_view.min_points = 0

        try:
            self.setup_view.min_account_age = max(0, int(self.min_account_age.value.strip())) if self.min_account_age.value.strip() else 0
        except ValueError:
            self.setup_view.min_account_age = 0

        try:
            self.setup_view.min_server_age = max(0, int(self.min_server_age.value.strip())) if self.min_server_age.value.strip() else 0
        except ValueError:
            self.setup_view.min_server_age = 0

        if self.custom_rules.value.strip():
            self.setup_view.custom_rules = [r.strip() for r in self.custom_rules.value.strip().split("\n") if r.strip()][:5]
        else:
            self.setup_view.custom_rules = []

        self.setup_view._build_layout()
        await interaction.response.edit_message(content=None, embed=None, view=self.setup_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in GiveawayRequirementsModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while saving giveaway requirements. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while saving giveaway requirements. Please try again.", ephemeral=True)
        except Exception:
            pass


class GiveawayCapModal(discord.ui.Modal, title="Set Participant Cap"):
    max_participants = discord.ui.TextInput(
        label="Max Participants Cap",
        placeholder="Leave empty or 0 for unlimited, e.g. 50",
        required=False,
        max_length=6,
    )

    def __init__(self, setup_view: "GiveawaySetupView"):
        super().__init__()
        self.setup_view = setup_view
        if self.setup_view.max_participants:
            self.max_participants.default = str(self.setup_view.max_participants)

    async def on_submit(self, interaction: discord.Interaction):
        val = self.max_participants.value.strip()
        if val and val.isdigit() and int(val) > 0:
            self.setup_view.max_participants = int(val)
        else:
            self.setup_view.max_participants = None

        self.setup_view._build_layout()
        await interaction.response.edit_message(content=None, embed=None, view=self.setup_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in GiveawayCapModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while setting participant cap. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while setting participant cap. Please try again.", ephemeral=True)
        except Exception:
            pass


class GiveawayDecisionDeadlineModal(discord.ui.Modal, title="Set Split & Steal Decision Time"):
    deadline_duration = discord.ui.TextInput(
        label="Decision Deadline (e.g. 12h, 24h, 48h, 2d)",
        placeholder="e.g. 24h, 12h, 48h",
        default="24h",
        required=True,
        max_length=20,
    )

    def __init__(self, setup_view: "GiveawaySetupView"):
        super().__init__()
        self.setup_view = setup_view
        self.deadline_duration.default = format_duration(self.setup_view.decision_deadline_delta)

    async def on_submit(self, interaction: discord.Interaction):
        delta = parse_duration(self.deadline_duration.value.strip())
        if not delta or delta.total_seconds() < 60:
            await interaction.response.send_message("❌ Invalid duration. Please provide a valid duration like `12h`, `24h`, or `2d`.", ephemeral=True)
            return
        self.setup_view.decision_deadline_delta = delta
        self.setup_view._build_layout()
        await interaction.response.edit_message(content=None, embed=None, view=self.setup_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in GiveawayDecisionDeadlineModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while setting decision deadline. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while setting decision deadline. Please try again.", ephemeral=True)
        except Exception:
            pass


class GiveawayRoleSelectView(ModernV2LayoutView):
    """Components V2 sub-view for selecting required role, blocked role, or ping role."""

    def __init__(self, setup_view: "GiveawaySetupView", mode: str) -> None:
        super().__init__(timeout=600.0)
        self.setup_view = setup_view
        self.mode = mode
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.setup_view.color)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_GIFT} Select {self.mode.capitalize()} Role"))
        container.add_item(discord.ui.TextDisplay("Choose a role from the dropdown below or clear your current selection."))
        container.add_item(discord.ui.Separator(visible=True))

        placeholder = "Select a Role to Ping on Launch..." if self.mode == "ping" else f"Select a {self.mode.capitalize()} Role..."
        role_select = discord.ui.RoleSelect(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            custom_id=f"gaw_rolesel_{self.mode}",
        )
        role_select.callback = self.role_selected
        row_sel = discord.ui.ActionRow()
        row_sel.add_item(role_select)
        container.add_item(row_sel)

        row_btns = discord.ui.ActionRow()
        clear_btn = discord.ui.Button(label="Clear Role", style=discord.ButtonStyle.danger)
        clear_btn.callback = self.clear_btn
        row_btns.add_item(clear_btn)

        back_btn = discord.ui.Button(label="Back to Setup", style=discord.ButtonStyle.secondary)
        back_btn.callback = self.back_btn
        row_btns.add_item(back_btn)

        container.add_item(row_btns)
        container.add_item(discord.ui.TextDisplay("-# Dexel Giveaways"))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.setup_view.host.id:
            await interaction.response.send_message("❌ Only the giveaway creator can configure these settings.", ephemeral=True)
            return False
        return True

    async def role_selected(self, interaction: discord.Interaction) -> None:
        selected_role = interaction.data["values"][0]
        role_id = int(selected_role)
        role_obj = interaction.guild.get_role(role_id)

        if self.mode == "required":
            self.setup_view.required_role = role_obj
        elif self.mode == "blocked":
            self.setup_view.blocked_role = role_obj
        elif self.mode == "ping":
            self.setup_view.ping_role = role_obj

        self.setup_view._build_layout()
        await interaction.response.edit_message(view=self.setup_view)

    async def clear_btn(self, interaction: discord.Interaction) -> None:
        if self.mode == "required":
            self.setup_view.required_role = None
        elif self.mode == "blocked":
            self.setup_view.blocked_role = None
        elif self.mode == "ping":
            self.setup_view.ping_role = None

        self.setup_view._build_layout()
        await interaction.response.edit_message(view=self.setup_view)

    async def back_btn(self, interaction: discord.Interaction) -> None:
        self.setup_view._build_layout()
        await interaction.response.edit_message(view=self.setup_view)


class GiveawayMultiplierRoleSelectView(ModernV2LayoutView):
    """Components V2 sub-view for assigning ticket multipliers to roles."""

    def __init__(self, setup_view: "GiveawaySetupView") -> None:
        super().__init__(timeout=600.0)
        self.setup_view = setup_view
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.setup_view.color)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_GIFT} Role Multipliers Configuration"))
        container.add_item(discord.ui.TextDisplay("Select a role below to configure its ticket multiplier weighting (2x - 10x)."))
        container.add_item(discord.ui.Separator(visible=True))

        role_select = discord.ui.RoleSelect(
            placeholder="Select a Role for Multiplier...",
            min_values=1,
            max_values=1,
            custom_id="gaw_rolesel_multiplier",
        )
        role_select.callback = self.role_selected
        row_sel = discord.ui.ActionRow()
        row_sel.add_item(role_select)
        container.add_item(row_sel)

        row_btns = discord.ui.ActionRow()
        clear_btn = discord.ui.Button(label="Clear All Multipliers", style=discord.ButtonStyle.danger)
        clear_btn.callback = self.clear_mults
        row_btns.add_item(clear_btn)

        back_btn = discord.ui.Button(label="Back to Setup", style=discord.ButtonStyle.secondary)
        back_btn.callback = self.back_btn
        row_btns.add_item(back_btn)

        container.add_item(row_btns)
        container.add_item(discord.ui.TextDisplay("-# Dexel Giveaways"))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.setup_view.host.id:
            await interaction.response.send_message("❌ Only the giveaway creator can configure these settings.", ephemeral=True)
            return False
        return True

    async def role_selected(self, interaction: discord.Interaction) -> None:
        selected_role_id = int(interaction.data["values"][0])

        class MultiplierInputModal(discord.ui.Modal, title="Assign Role Ticket Multiplier"):
            mult_val = discord.ui.TextInput(
                label="Ticket Multiplier (2x - 10x)",
                placeholder="e.g. 2, 3, 5",
                default="2",
                required=True,
                max_length=2,
            )

            def __init__(self, outer_setup: "GiveawaySetupView", r_id: int) -> None:
                super().__init__()
                self.outer_setup = outer_setup
                self.r_id = r_id

            async def on_submit(self, modal_interaction: discord.Interaction) -> None:
                val = 2
                try:
                    val = max(1, min(10, int(self.mult_val.value.strip())))
                    self.outer_setup.ticket_multipliers[str(self.r_id)] = val
                except ValueError:
                    pass

                self.outer_setup._build_layout()
                await modal_interaction.response.edit_message(view=self.outer_setup)

            async def on_error(self, modal_interaction: discord.Interaction, error: Exception) -> None:
                logger.error(f"Error in MultiplierInputModal: {error}", exc_info=error)
                try:
                    if not modal_interaction.response.is_done():
                        await modal_interaction.response.send_message("An error occurred while saving multiplier.", ephemeral=True)
                    else:
                        await modal_interaction.followup.send("An error occurred while saving multiplier.", ephemeral=True)
                except Exception:
                    pass

        await interaction.response.send_modal(MultiplierInputModal(self.setup_view, selected_role_id))

    async def clear_mults(self, interaction: discord.Interaction) -> None:
        self.setup_view.ticket_multipliers = {}
        self.setup_view._build_layout()
        await interaction.response.edit_message(view=self.setup_view)

    async def back_btn(self, interaction: discord.Interaction) -> None:
        self.setup_view._build_layout()
        await interaction.response.edit_message(view=self.setup_view)


class GiveawaySetupView(ModernV2LayoutView):
    """Modern Components V2 Setup Dashboard with nested buttons and native dividers."""

    def __init__(
        self,
        bot: commands.Bot,
        channel: discord.TextChannel,
        host: discord.Member,
        prize: str,
        duration_delta: timedelta,
        winner_count: int,
        claim_info: str,
        ping_role: Optional[discord.Role] = None,
    ) -> None:
        super().__init__(timeout=600.0)
        self.bot = bot
        self.channel = channel
        self.host = host
        self.prize = prize
        self.duration_delta = duration_delta
        self.winner_count = winner_count
        self.claim_info = claim_info
        self.ping_role: Optional[discord.Role] = ping_role

        # Flashy accent color
        self.color: discord.Color = get_random_giveaway_color()

        # Optional filters & format
        self.giveaway_type: str = "standard"  # "standard" or "split_or_steal"
        self.decision_deadline_delta: timedelta = timedelta(hours=24)
        self.min_points: int = 0
        self.min_account_age: int = 0
        self.min_server_age: int = 0
        self.required_role: Optional[discord.Role] = None
        self.blocked_role: Optional[discord.Role] = None
        self.ticket_multipliers: Dict[str, int] = {}
        self.max_participants: Optional[int] = None
        self.custom_rules: List[str] = []

        self._build_layout()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.host.id:
            await interaction.response.send_message(
                f"❌ Only the host (<@{self.host.id}>) who initiated this setup can configure parameters.",
                ephemeral=True,
            )
            return False
        return True

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.color)

        # Title & Subtitle
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_GIFT} Giveaway Setup Dashboard\n*Fine-tune optional entry filters, format, roles, and multipliers, or click **Launch Giveaway** when ready.*"))
        container.add_item(discord.ui.Separator(visible=True))

        dur_str = format_duration(self.duration_delta)
        format_display = "Split or Steal (Game Theory, 2 Finalists)" if self.giveaway_type == "split_or_steal" else f"{self.winner_count} Winner(s)"
        ping_display = self.ping_role.mention if self.ping_role else "None"

        # Main Info
        info_items = [
            f"**Prize:** {self.prize}",
            f"**Format:** {format_display}",
            f"**Duration:** `{dur_str}` *(Timer begins immediately upon launch)*",
            f"**Target Channel:** {self.channel.mention}",
            f"**Notification Ping:** {ping_display}",
        ]
        if self.giveaway_type == "split_or_steal":
            deadline_str = format_duration(self.decision_deadline_delta)
            info_items.append(f"**Split & Steal Decision Window:** `{deadline_str}`")

        info_lines = ["**Prize & Configuration**"]
        for i, it in enumerate(info_items):
            prefix = EMOJI_REPLY if i == len(info_items) - 1 else EMOJI_REPLYCONT
            info_lines.append(f"{prefix} {it}")

        container.add_item(discord.ui.TextDisplay("\n".join(info_lines)))

        # Filters
        req_items = []
        if self.required_role:
            req_items.append(f"**Required Role:** {self.required_role.mention}")
        if self.blocked_role:
            req_items.append(f"**Blocked Role:** {self.blocked_role.mention}")
        if self.min_points > 0:
            req_items.append(f"**Activity Points:** `{self.min_points} pts`")
        if self.min_account_age > 0:
            req_items.append(f"**Account Age:** `{self.min_account_age}+ days`")
        if self.min_server_age > 0:
            req_items.append(f"**Server Membership:** `{self.min_server_age}+ days`")
        if self.max_participants:
            req_items.append(f"**Participant Cap:** `{self.max_participants} entrants`")
        if self.ticket_multipliers:
            mult_strs = [f"<@&{r_id}> ({m}x)" for r_id, m in self.ticket_multipliers.items()]
            req_items.append(f"**Multipliers:** {', '.join(mult_strs)}")

        if req_items:
            req_lines = ["**Filters & Eligibility**"]
            for i, it in enumerate(req_items):
                prefix = EMOJI_REPLY if i == len(req_items) - 1 else EMOJI_REPLYCONT
                req_lines.append(f"{prefix} {it}")
            container.add_item(discord.ui.TextDisplay("\n".join(req_lines)))
        else:
            container.add_item(discord.ui.TextDisplay(f"**Filters & Eligibility**\n{EMOJI_REPLY} None (Open to everyone)"))

        if self.custom_rules:
            rule_lines = [f"{i+1}. {r}" for i, r in enumerate(self.custom_rules)]
            container.add_item(discord.ui.TextDisplay("**Custom Instructions**\n" + "\n".join(rule_lines)))

        # Separator & Footer microcopy
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Dexel Giveaways • Click 'Launch Giveaway' to publish."))

        # Row 0 Buttons (Inside Container)
        row0 = discord.ui.ActionRow()
        btn_reqs = discord.ui.Button(label="Requirements", style=discord.ButtonStyle.primary)
        btn_reqs.callback = self.set_reqs_btn
        row0.add_item(btn_reqs)

        btn_req_role = discord.ui.Button(label="Required Role", style=discord.ButtonStyle.secondary)
        btn_req_role.callback = self.set_req_role_btn
        row0.add_item(btn_req_role)

        btn_blocked_role = discord.ui.Button(label="Blocked Role", style=discord.ButtonStyle.secondary)
        btn_blocked_role.callback = self.set_blocked_role_btn
        row0.add_item(btn_blocked_role)

        btn_ping_role = discord.ui.Button(label="Ping Role", style=discord.ButtonStyle.secondary)
        btn_ping_role.callback = self.set_ping_role_btn
        row0.add_item(btn_ping_role)

        # Row 1 Buttons (Inside Container)
        row1 = discord.ui.ActionRow()
        btn_mults = discord.ui.Button(label="Multipliers", style=discord.ButtonStyle.secondary)
        btn_mults.callback = self.set_mults_btn
        row1.add_item(btn_mults)

        btn_cap = discord.ui.Button(label="Max Cap", style=discord.ButtonStyle.secondary)
        btn_cap.callback = self.set_cap_btn
        row1.add_item(btn_cap)

        format_label = "Format: Split & Steal" if self.giveaway_type == "split_or_steal" else "Format: Standard"
        format_style = discord.ButtonStyle.primary if self.giveaway_type == "split_or_steal" else discord.ButtonStyle.secondary
        btn_format = discord.ui.Button(label=format_label, style=format_style)
        btn_format.callback = self.format_toggle_btn
        row1.add_item(btn_format)

        btn_decision = discord.ui.Button(label="Decision Time", style=discord.ButtonStyle.secondary, disabled=(self.giveaway_type != "split_or_steal"))
        btn_decision.callback = self.decision_time_btn
        row1.add_item(btn_decision)

        # Row 2 Buttons (Inside Container)
        row2 = discord.ui.ActionRow()
        btn_launch = discord.ui.Button(label="Launch Giveaway", style=discord.ButtonStyle.success)
        btn_launch.callback = self.launch_btn
        row2.add_item(btn_launch)

        btn_cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.danger)
        btn_cancel.callback = self.cancel_btn
        row2.add_item(btn_cancel)

        container.add_item(row0)
        container.add_item(row1)
        container.add_item(row2)
        self.add_item(container)

    async def set_reqs_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(GiveawayRequirementsModal(self))

    async def set_req_role_btn(self, interaction: discord.Interaction) -> None:
        view = GiveawayRoleSelectView(self, mode="required")
        await interaction.response.edit_message(view=view)

    async def set_blocked_role_btn(self, interaction: discord.Interaction) -> None:
        view = GiveawayRoleSelectView(self, mode="blocked")
        await interaction.response.edit_message(view=view)

    async def set_ping_role_btn(self, interaction: discord.Interaction) -> None:
        view = GiveawayRoleSelectView(self, mode="ping")
        await interaction.response.edit_message(view=view)

    async def set_mults_btn(self, interaction: discord.Interaction) -> None:
        view = GiveawayMultiplierRoleSelectView(self)
        await interaction.response.edit_message(view=view)

    async def set_cap_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(GiveawayCapModal(self))

    async def format_toggle_btn(self, interaction: discord.Interaction) -> None:
        if self.giveaway_type == "standard":
            self.giveaway_type = "split_or_steal"
            self.winner_count = 2
        else:
            self.giveaway_type = "standard"
            self.winner_count = 1

        self._build_layout()
        await interaction.response.edit_message(view=self)

    async def decision_time_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(GiveawayDecisionDeadlineModal(self))

    async def launch_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        now = datetime.now(timezone.utc)
        ends_at = now + self.duration_delta

        gaw_id = await db.create_giveaway(
            guild_id=interaction.guild_id,
            channel_id=self.channel.id,
            host_id=self.host.id,
            prize=self.prize,
            winner_count=self.winner_count if self.giveaway_type != "split_or_steal" else 2,
            ends_at=ends_at,
            max_participants=self.max_participants,
            min_points=self.min_points,
            required_role_id=self.required_role.id if self.required_role else None,
            blocked_role_id=self.blocked_role.id if self.blocked_role else None,
            min_account_age=self.min_account_age,
            min_server_age=self.min_server_age,
            ticket_multipliers=self.ticket_multipliers,
            custom_rules=self.custom_rules,
            claim_info=self.claim_info,
            giveaway_type=self.giveaway_type,
            decision_deadline=None,
            decision_duration_seconds=int(self.decision_deadline_delta.total_seconds()) if self.giveaway_type == "split_or_steal" else 86400,
            color=self.color.value,
        )

        giveaway_dict = dict(await db.get_giveaway(gaw_id))
        view = GiveawayView(gaw_id, entry_count=0, giveaway=giveaway_dict)

        content = self.ping_role.mention if self.ping_role else None
        try:
            msg = await self.channel.send(
                content=content,
                embed=None,
                view=view,
                allowed_mentions=discord.AllowedMentions(roles=True, everyone=True, users=True),
            )
            await db.update_giveaway_message_id(gaw_id, msg.id)
            self.bot.add_view(view, message_id=msg.id)
        except discord.Forbidden:
            await interaction.followup.send(
                f"Failed to send giveaway message to {self.channel.mention}. Check bot channel permissions.",
                ephemeral=True,
            )
            return
        except Exception as e:
            logger.error(f"Error launching giveaway: {e}")
            await interaction.followup.send("An unexpected error occurred while launching.", ephemeral=True)
            return

        for item in self.walk_components():
            if hasattr(item, "disabled"):
                item.disabled = True

        launch_view = create_v2_card_view(
            title="Giveaway Launched",
            description=f"Your giveaway for **{self.prize}** is now live in {self.channel.mention}!\n\n{EMOJI_REPLYCONT} **Giveaway ID:** `{gaw_id}`\n{EMOJI_REPLY} [Jump to Giveaway]({msg.jump_url})",
            accent_color=self.color,
        )
        await interaction.edit_original_response(view=launch_view)

    async def cancel_btn(self, interaction: discord.Interaction) -> None:
        cancelled_view = create_v2_card_view("Giveaway Setup Cancelled", "The giveaway setup session was cancelled.", accent_color=self.color)
        await interaction.response.edit_message(view=cancelled_view)


class GiveawayInitialModal(discord.ui.Modal, title="Create a Giveaway"):
    prize = discord.ui.TextInput(
        label="Prize Name / Description",
        placeholder="e.g. Discord Nitro 1 Month, Steam Game Key",
        required=True,
        max_length=200,
    )
    duration = discord.ui.TextInput(
        label="Duration (e.g. 30m, 2h, 1d, 1h30m)",
        placeholder="e.g. 1d, 12h, 30m",
        required=True,
        max_length=20,
    )
    winners = discord.ui.TextInput(
        label="Number of Winners (Ignored if Split & Steal)",
        placeholder="1",
        default="1",
        required=True,
        max_length=3,
    )
    claim_info = discord.ui.TextInput(
        label="Claim Instructions (DM'd to winners)",
        placeholder="e.g. DM the host or open a support ticket to claim.",
        default="Contact the host to claim your prize.",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=300,
    )

    def __init__(self, bot: commands.Bot, channel: discord.TextChannel, ping_role: Optional[discord.Role] = None) -> None:
        super().__init__()
        self.bot = bot
        self.channel = channel
        self.ping_role = ping_role

    async def on_submit(self, interaction: discord.Interaction) -> None:
        time_delta = parse_duration(self.duration.value)
        if not time_delta or time_delta.total_seconds() <= 0:
            await interaction.response.send_message(
                "❌ Invalid duration format! Use formats like `30m`, `2h`, `1d`, `1h30m`.", ephemeral=True
            )
            return

        try:
            winner_count = max(1, int(self.winners.value.strip()))
        except ValueError:
            await interaction.response.send_message("❌ Winner count must be a valid positive number.", ephemeral=True)
            return

        setup_view = GiveawaySetupView(
            bot=self.bot,
            channel=self.channel,
            host=interaction.user, # type: ignore
            prize=self.prize.value.strip(),
            duration_delta=time_delta,
            winner_count=winner_count,
            claim_info=self.claim_info.value.strip() or "Contact the host to claim your prize.",
            ping_role=self.ping_role,
        )

        await interaction.response.send_message(
            view=setup_view,
            ephemeral=False,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in GiveawayInitialModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while launching the giveaway setup wizard. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while launching the giveaway setup wizard. Please try again.", ephemeral=True)
        except Exception:
            pass


class GiveawayInfoActionView(ModernV2LayoutView):
    """Components V2 Host action view in /giveaway info dashboard."""

    def __init__(
        self,
        cog: "Giveaway",
        giveaway_id: int,
        status: str,
        prize: str,
        host_id: int,
        channel_id: int,
        ends_ts: int,
        total_entrants: int,
        total_tickets: int,
        avg_tickets: float,
        mult_lines: List[str],
        top_lines: List[str],
        accent_color: Optional[discord.Color] = None,
    ) -> None:
        super().__init__(timeout=600.0)
        self.cog = cog
        self.giveaway_id = giveaway_id
        self.status = status
        self.prize = prize
        self.host_id = host_id
        self.channel_id = channel_id
        self.ends_ts = ends_ts
        self.total_entrants = total_entrants
        self.total_tickets = total_tickets
        self.avg_tickets = avg_tickets
        self.mult_lines = mult_lines
        self.top_lines = top_lines
        self.accent_color = accent_color or COLOR_DEFAULT
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.accent_color)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_GIFT} Giveaway Analytics • ID `{self.giveaway_id}`"))

        main_items = [
            f"**Prize:** {self.prize}",
            f"**Status:** `{self.status.capitalize()}`",
            f"**Host:** <@{self.host_id}>",
            f"**Channel:** <#{self.channel_id}>",
            f"**Ends/Ended:** <t:{self.ends_ts}:F> (<t:{self.ends_ts}:R>)",
        ]
        lines = []
        for i, it in enumerate(main_items):
            prefix = EMOJI_REPLY if i == len(main_items) - 1 else EMOJI_REPLYCONT
            lines.append(f"{prefix} {it}")
        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        container.add_item(discord.ui.Separator(visible=True))

        pool_items = [
            f"**Total Entrants:** `{self.total_entrants}`",
            f"**Total Pool Tickets:** `{self.total_tickets}`",
            f"**Avg Tickets / User:** `{self.avg_tickets:.2f}`",
        ]
        p_lines = ["**Participation & Ticket Pool**"]
        for i, it in enumerate(pool_items):
            prefix = EMOJI_REPLY if i == len(pool_items) - 1 else EMOJI_REPLYCONT
            p_lines.append(f"{prefix} {it}")

        if self.mult_lines:
            p_lines.append("\n**Ticket Multipliers:**")
            p_lines.extend(self.mult_lines)

        container.add_item(discord.ui.TextDisplay("\n".join(p_lines)))

        if self.top_lines:
            container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay("**Top Ticket Holders:**\n" + "\n".join(self.top_lines)))

        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        if self.status == "active":
            pause_btn = discord.ui.Button(label="Pause", style=discord.ButtonStyle.secondary)
            pause_btn.callback = self.pause_resume_btn
            row.add_item(pause_btn)

            end_btn = discord.ui.Button(label="End Early", style=discord.ButtonStyle.danger)
            end_btn.callback = self.end_btn
            row.add_item(end_btn)
        elif self.status == "paused":
            resume_btn = discord.ui.Button(label="Resume", style=discord.ButtonStyle.success)
            resume_btn.callback = self.pause_resume_btn
            row.add_item(resume_btn)

            end_btn = discord.ui.Button(label="End Early", style=discord.ButtonStyle.danger)
            end_btn.callback = self.end_btn
            row.add_item(end_btn)

        if len(row.children) > 0:
            container.add_item(row)

        container.add_item(discord.ui.TextDisplay("-# Dexel Giveaways Analytics"))
        self.add_item(container)

    async def pause_resume_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if self.status == "active":
            success, msg = await self.cog.pause_giveaway_internal(self.giveaway_id, interaction.guild_id)
            if success:
                self.status = "paused"
                self._build_layout()
                await interaction.edit_original_response(view=self)
                await interaction.followup.send(f"⏸️ Giveaway `{self.giveaway_id}` paused.", ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
        elif self.status == "paused":
            success, msg = await self.cog.resume_giveaway_internal(self.giveaway_id, interaction.guild_id)
            if success:
                self.status = "active"
                self._build_layout()
                await interaction.edit_original_response(view=self)
                await interaction.followup.send(f"▶️ Giveaway `{self.giveaway_id}` resumed.", ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)

    async def end_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        success, winners = await self.cog.conclude_giveaway(self.giveaway_id)
        if success:
            self.status = "ended"
            self._build_layout()
            await interaction.edit_original_response(view=self)
            w_str = ", ".join(f"<@{w}>" for w in winners) if winners else "No valid entries"
            await interaction.followup.send(f"✅ Giveaway `{self.giveaway_id}` ended early! Winners: {w_str}", ephemeral=True)
        else:
            await interaction.followup.send(f"Could not end giveaway `{self.giveaway_id}`.", ephemeral=True)


# ==========================================
# Main Cog Implementation
# ==========================================

@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
@app_commands.allowed_installs(guilds=True, users=False)
class Giveaway(commands.GroupCog, name="giveaway", description="Giveaway management commands"):
    """Professional, feature-rich Giveaway system for Dexel with Game Theory Split or Steal."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._concluding_giveaways: set[int] = set()
        self.giveaway_check_loop.start()

    def cog_unload(self):
        self.giveaway_check_loop.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        # Register persistent views for all active and paused giveaways
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            return

        active_gaws = await db.get_active_giveaways(include_paused=True)
        for gaw in active_gaws:
            g_id = gaw["giveaway_id"]
            cnt = await db.get_giveaway_entry_count(g_id)
            is_paused = gaw.get("status") == "paused"
            view = GiveawayView(g_id, cnt, is_paused=is_paused, giveaway=dict(gaw))
            self.bot.add_view(view, message_id=gaw["message_id"])

        logger.info(f"Registered persistent views for {len(active_gaws)} active/paused giveaways.")

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        """Global interaction fallback for persistent giveaway interactions."""
        if not interaction.data or "custom_id" not in interaction.data:
            return
        custom_id = str(interaction.data.get("custom_id", ""))

        if not custom_id.startswith("gaw:"):
            return

        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            if not interaction.response.is_done():
                await interaction.response.send_message("Database unavailable.", ephemeral=True)
            return

        # 1. DM Leave Giveaway
        if custom_id.startswith("gaw:dm_leave:"):
            if interaction.response.is_done():
                return
            parts = custom_id.split(":")
            if len(parts) >= 4:
                g_id = int(parts[2])
                u_id = int(parts[3])

                removed = await db.remove_giveaway_entry(g_id, u_id)
                if removed:
                    await interaction.response.edit_message(
                        content="❌ **You have successfully left this giveaway.** Your entry has been removed from the pool.",
                        embed=None,
                        view=None,
                    )
                    giveaway = await db.get_giveaway(g_id)
                    if giveaway:
                        guild = self.bot.get_guild(giveaway["guild_id"])
                        channel = guild.get_channel(giveaway["channel_id"]) if guild else None
                        if channel:
                            try:
                                msg = await channel.fetch_message(giveaway["message_id"])
                                new_count = await db.get_giveaway_entry_count(g_id)
                                view = GiveawayView(g_id, new_count, is_paused=(giveaway.get("status") == "paused"), giveaway=dict(giveaway))
                                await msg.edit(embed=None, view=view)
                            except Exception:
                                pass
                else:
                    await interaction.response.send_message("You are no longer in this giveaway.", ephemeral=True)

        # 2. Split or Steal DM Decision Buttons
        elif custom_id.startswith("gaw:ss_split:") or custom_id.startswith("gaw:ss_steal:"):
            if interaction.response.is_done():
                return
            parts = custom_id.split(":")
            if len(parts) >= 4:
                choice = "split" if "ss_split" in parts[1] else "steal"
                g_id = int(parts[2])
                u_id = int(parts[3])

                gaw = await db.get_giveaway(g_id)
                if not gaw or gaw["status"] != "decision_pending":
                    await interaction.response.send_message("This Split or Steal decision round has already ended.", ephemeral=True)
                    return

                await interaction.response.defer()
                updated_data = await db.update_split_steal_decision(g_id, u_id, choice)
                color = discord.Color(gaw.get("color")) if gaw.get("color") else get_random_giveaway_color(g_id)
                confirm_view = create_v2_card_view(
                    title=f"Decision Locked In • {choice.upper()}",
                    description=(
                        f"You have chosen **{choice.upper()}**!\n\n"
                        f"{EMOJI_REPLYCONT} Your choice is secret and securely locked. Awaiting the other finalist's decision.\n"
                        f"{EMOJI_REPLY} Once both choices are recorded (or the deadline expires), the outcome will be revealed in the server!"
                    ),
                    accent_color=color,
                )
                try:
                    await interaction.edit_original_response(view=confirm_view)
                except Exception:
                    pass

                finalists = gaw.get("winners") or []
                if isinstance(finalists, str):
                    try:
                        finalists = json.loads(finalists)
                    except Exception:
                        finalists = []

                if len(finalists) == 2 and all(str(f_id) in (updated_data or {}) for f_id in finalists):
                    await self.resolve_split_steal(g_id)

        # 3. Split or Steal Reroll Button
        elif custom_id.startswith("gaw:ss_reroll:"):
            if interaction.response.is_done():
                return
            parts = custom_id.split(":")
            if len(parts) >= 3:
                g_id = int(parts[2])
                gaw = await db.get_giveaway(g_id)
                if not gaw:
                    await interaction.response.send_message("Giveaway not found.", ephemeral=True)
                    return

                is_host = interaction.user.id == gaw["host_id"]
                perms = interaction.user.guild_permissions if hasattr(interaction.user, "guild_permissions") else None
                has_admin = perms and (perms.manage_events or perms.administrator)
                if not (is_host or has_admin):
                    await interaction.response.send_message(
                        "Only the giveaway host or server administrators can reroll finalists.", ephemeral=True
                    )
                    return

                await interaction.response.defer()
                try:
                    await interaction.edit_original_response(view=None)
                except Exception:
                    pass
                if interaction.guild:
                    await self.reroll_split_steal_finalists(g_id, interaction.guild)

    @tasks.loop(seconds=hyperparams.GIVEAWAY_LOOP_SECONDS)
    async def giveaway_check_loop(self):
        """Background task loop evaluating active and pending Split or Steal giveaways."""
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            return

        try:
            now = datetime.now(timezone.utc)

            # 1. Check active giveaways for timer expiration or cap reach
            active_gaws = await db.get_active_giveaways(include_paused=False)
            for gaw in active_gaws:
                try:
                    ends_at = gaw["ends_at"]
                    g_id = gaw["giveaway_id"]

                    if ends_at.tzinfo is None:
                        ends_at = ends_at.replace(tzinfo=timezone.utc)

                    if ends_at <= now:
                        await self.conclude_giveaway(g_id)
                    else:
                        max_parts = gaw.get("max_participants")
                        if max_parts:
                            cnt = await db.get_giveaway_entry_count(g_id)
                            if cnt >= max_parts:
                                await self.conclude_giveaway(g_id)
                except Exception as gaw_err:
                    logger.error(f"Error evaluating active giveaway #{gaw.get('giveaway_id', 'unknown')}: {gaw_err}", exc_info=True)

            # 2. Check pending Split or Steal giveaways for decision deadline expiration
            pending_gaws = await db.get_pending_decision_giveaways()
            for pgaw in pending_gaws:
                try:
                    deadline = pgaw.get("decision_deadline")
                    if not deadline:
                        continue
                    if deadline.tzinfo is None:
                        deadline = deadline.replace(tzinfo=timezone.utc)

                    if deadline <= now:
                        await self.handle_expired_split_steal(pgaw["giveaway_id"])
                except Exception as pgaw_err:
                    logger.error(f"Error evaluating pending giveaway #{pgaw.get('giveaway_id', 'unknown')}: {pgaw_err}", exc_info=True)

        except Exception as e:
            logger.error(f"Error in giveaway_check_loop: {e}")

    @giveaway_check_loop.before_loop
    async def before_loop(self):
        await self.bot.wait_until_ready()

    async def conclude_giveaway(self, giveaway_id: int) -> Tuple[bool, List[int]]:
        """Concludes an active giveaway, handles Standard or Split or Steal resolution."""
        if giveaway_id in self._concluding_giveaways:
            return False, []
        self._concluding_giveaways.add(giveaway_id)

        try:
            db: DatabaseManager = getattr(self.bot, "db_manager", None)
            if not db:
                return False, []

            giveaway = await db.get_giveaway(giveaway_id)
            if not giveaway or giveaway["status"] not in ("active", "paused"):
                return False, []

            entries = await db.get_giveaway_entries(giveaway_id)
            winner_count = giveaway["winner_count"]
            giveaway_type = giveaway.get("giveaway_type", "standard")

            # Build weighted entry pool
            pool = []
            for entry in entries:
                u_id = entry["user_id"]
                t_cnt = entry.get("ticket_count", 1)
                pool.extend([u_id] * t_cnt)

            # ----------------------------------------------------
            # SPLIT OR STEAL GAME THEORY WORKFLOW
            # ----------------------------------------------------
            if giveaway_type == "split_or_steal":
                unique_participants = list(set(pool))
                guild = self.bot.get_guild(giveaway["guild_id"])
                channel = guild.get_channel(giveaway["channel_id"]) if guild else None

                if len(unique_participants) < 2:
                    # Not enough entrants for a 2-player game theory match
                    status = "ended"
                    selected_winners = unique_participants[:1]
                    await db.end_giveaway(giveaway_id, status, selected_winners)

                    ended_view = GiveawayView(giveaway_id, len(entries), is_ended=True, winners=selected_winners, giveaway=dict(giveaway))
                    if channel:
                        try:
                            msg = await channel.fetch_message(giveaway["message_id"])
                            await msg.edit(embed=None, view=ended_view)
                            if selected_winners:
                                await channel.send(f"<@{selected_winners[0]}> won **{giveaway['prize']}** (Only 1 eligible entrant for Split & Steal)!")
                            else:
                                await channel.send(f"The Split or Steal giveaway for **{giveaway['prize']}** ended with no valid entries.")
                        except Exception:
                            pass
                    return True, selected_winners

                # Draw exactly 2 unique finalists with pool pruning
                finalists = []
                while len(finalists) < 2 and pool:
                    chosen = random.choice(pool)
                    if chosen not in finalists:
                        finalists.append(chosen)
                        pool = [u for u in pool if u != chosen]

                now = datetime.now(timezone.utc)
                dur_secs = giveaway.get("decision_duration_seconds") or 86400
                decision_deadline = now + timedelta(seconds=dur_secs)

                await db.set_giveaway_decision_pending(giveaway_id, finalists, decision_deadline)
                updated_gaw = dict(await db.get_giveaway(giveaway_id))

                # Edit channel message to show Decision Pending container
                pending_view = GiveawayView(giveaway_id, len(entries), giveaway=updated_gaw)

                if channel:
                    try:
                        msg = await channel.fetch_message(giveaway["message_id"])
                        await msg.edit(embed=None, view=pending_view)
                        dead_ts = int(decision_deadline.timestamp())
                        color = discord.Color(giveaway.get("color")) if giveaway.get("color") else get_random_giveaway_color(giveaway_id)
                        finalists_desc = (
                            f"Congratulations to the 2 drawn finalists! Both of you have been selected to compete for **{giveaway['prize']}**!\n\n"
                            f"Private decision prompts have been sent to your Direct Messages. Check your DMs and lock in your secret choice before time runs out!\n\n"
                            f"{EMOJI_REPLYCONT} **Finalists:** <@{finalists[0]}> & <@{finalists[1]}>\n"
                            f"{EMOJI_REPLYCONT} **Decision Deadline:** <t:{dead_ts}:F> (<t:{dead_ts}:R>)\n"
                            f"{EMOJI_REPLY} **Game Theory Matrix:**\n"
                            f"• Both Split ➔ Shared Victory (50% / 50%)\n"
                            f"• Steal vs Split ➔ Stealer takes 100%, Splitter 0%\n"
                            f"• Both Steal ➔ Mutual Loss (nobody wins)"
                        )
                        finalists_view = create_v2_card_view(
                            title=f"Split or Steal — Finalists Chosen",
                            description=finalists_desc,
                            footer=f"Giveaway ID: {giveaway_id} • Dexel Game Theory",
                            accent_color=color,
                        )

                        await channel.send(
                            content=f"<@{finalists[0]}> <@{finalists[1]}>",
                            view=finalists_view,
                            allowed_mentions=discord.AllowedMentions(users=True),
                        )
                    except Exception as e:
                        logger.warning(f"Could not update channel on Split & Steal final draw: {e}")

                # Send Educational Game Theory DM to both finalists
                for f_id in finalists:
                    try:
                        u_obj = await self.bot.fetch_user(f_id)
                        if u_obj:
                            dm_view = SplitOrStealDMView(
                                giveaway_id,
                                f_id,
                                self,
                                prize=giveaway["prize"],
                                guild_name=guild.name if guild else "the server",
                            )
                            await u_obj.send(view=dm_view)
                    except Exception as e:
                        logger.warning(f"Could not send Split or Steal DM to finalist {f_id}: {e}")

                return True, finalists

            # ----------------------------------------------------
            # STANDARD GIVEAWAY WORKFLOW
            # ----------------------------------------------------
            selected_winners = []
            if pool:
                unique_participants = list(set(pool))
                desired_count = min(winner_count, len(unique_participants))

                while len(selected_winners) < desired_count and pool:
                    chosen = random.choice(pool)
                    if chosen not in selected_winners:
                        selected_winners.append(chosen)
                        pool = [u for u in pool if u != chosen]

            status = "ended"
            await db.end_giveaway(giveaway_id, status, selected_winners)

            guild = self.bot.get_guild(giveaway["guild_id"])
            channel = guild.get_channel(giveaway["channel_id"]) if guild else None

            ended_view = GiveawayView(
                giveaway_id,
                len(entries),
                is_ended=True,
                winners=selected_winners,
                giveaway=dict(giveaway),
            )

            if channel:
                try:
                    msg = await channel.fetch_message(giveaway["message_id"])
                    await msg.edit(embed=None, view=ended_view)
                except Exception as e:
                    logger.error(f"Failed to edit giveaway end message {giveaway['message_id']}: {e}")

                if selected_winners:
                    w_mentions = ", ".join(f"<@{w}>" for w in selected_winners)
                    announcement = f"Congratulations {w_mentions}! You won **{giveaway['prize']}**!"
                else:
                    announcement = f"The giveaway for **{giveaway['prize']}** has ended, but there were no valid entries."

                try:
                    await channel.send(announcement)
                except Exception:
                    pass

            # Send Auto-DM Notifications to Winners
            claim_info = giveaway.get("claim_info") or "Please contact the giveaway host to claim your prize."
            host_id = giveaway["host_id"]
            prize_name = giveaway["prize"]
            server_name = guild.name if guild else "the server"

            for winner_id in selected_winners:
                try:
                    user = await self.bot.fetch_user(winner_id)
                    if user:
                        dm_view = create_v2_card_view(
                            title="You Won a Giveaway!",
                            description=f"Congratulations! You won **{prize_name}** in **{server_name}**!",
                            fields=[
                                ("Host", f"<@{host_id}>", True),
                                ("Claim Instructions", claim_info, False),
                            ],
                            footer=f"Giveaway ID: {giveaway_id} • Dexel Bot",
                            accent_color=COLOR_DEFAULT,
                        )
                        await user.send(view=dm_view)
                except Exception as e:
                    logger.warning(f"Could not send winner DM to user {winner_id}: {e}")

            return True, selected_winners
        finally:
            self._concluding_giveaways.discard(giveaway_id)

    async def resolve_split_steal(self, giveaway_id: int):
        """Evaluates decisions once both finalists have submitted their choices."""
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            return

        giveaway = await db.get_giveaway(giveaway_id)
        if not giveaway or giveaway["status"] != "decision_pending":
            return

        finalists = giveaway.get("winners") or []
        if isinstance(finalists, str):
            try:
                finalists = json.loads(finalists)
            except Exception:
                finalists = []

        if len(finalists) != 2:
            return

        p1, p2 = finalists[0], finalists[1]
        data = giveaway.get("split_steal_data") or {}
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                data = {}

        c1 = data.get(str(p1), "").lower()
        c2 = data.get(str(p2), "").lower()

        if not c1 or not c2:
            return

        prize = giveaway["prize"]
        guild = self.bot.get_guild(giveaway["guild_id"])
        channel = guild.get_channel(giveaway["channel_id"]) if guild else None

        u1 = self.bot.get_user(p1)
        if not u1:
            try:
                u1 = await self.bot.fetch_user(p1)
            except Exception:
                u1 = None

        u2 = self.bot.get_user(p2)
        if not u2:
            try:
                u2 = await self.bot.fetch_user(p2)
            except Exception:
                u2 = None

        name1 = u1.display_name if u1 else "Player 1"
        name2 = u2.display_name if u2 else "Player 2"

        # Determine Game Theory Outcome
        winners = []
        if c1 == "split" and c2 == "split":
            winners = [p1, p2]
            outcome_title = "MUTUAL COOPERATION! (Shared Victory)"
            outcome_desc = (
                f"Both <@{p1}> and <@{p2}> chose **SPLIT**!\n\n"
                f"Both players win and split **{prize}** equally (50/50)!"
            )
            color = COLOR_DEFAULT
        elif c1 == "steal" and c2 == "split":
            winners = [p1]
            outcome_title = f"BETRAYAL! {name1} Steals Everything!"
            outcome_desc = (
                f"<@{p1}> chose **STEAL** while <@{p2}> chose **SPLIT**!\n\n"
                f"<@{p1}> takes 100% of **{prize}**!\n"
                f"<@{p2}> walked away empty-handed."
            )
            color = COLOR_DEFAULT
        elif c1 == "split" and c2 == "steal":
            winners = [p2]
            outcome_title = f"BETRAYAL! {name2} Steals Everything!"
            outcome_desc = (
                f"<@{p2}> chose **STEAL** while <@{p1}> chose **SPLIT**!\n\n"
                f"<@{p2}> takes 100% of **{prize}**!\n"
                f"<@{p1}> walked away empty-handed."
            )
            color = COLOR_DEFAULT
        else:
            # Both chose STEAL
            winners = []
            outcome_title = "MUTUAL DESTRUCTION! (Greed Penalty)"
            outcome_desc = (
                f"Both <@{p1}> and <@{p2}> chose **STEAL**!\n\n"
                f"Greed penalty triggered: **Neither player wins {prize}!**"
            )
            color = COLOR_DEFAULT

        await db.end_giveaway(giveaway_id, "ended", winners)
        updated_gaw = dict(await db.get_giveaway(giveaway_id))

        # Update Channel Message
        entries_count = await db.get_giveaway_entry_count(giveaway_id)
        ended_view = GiveawayView(giveaway_id, entries_count, is_ended=True, winners=winners, giveaway=updated_gaw)

        if channel:
            try:
                msg = await channel.fetch_message(giveaway["message_id"])
                await msg.edit(embed=None, view=ended_view)

                reveal_desc = (
                    f"{outcome_desc}\n\n"
                    f"{EMOJI_REPLYCONT} **Player 1 ({name1}):** **{c1.upper()}** (<@{p1}>)\n"
                    f"{EMOJI_REPLY} **Player 2 ({name2}):** **{c2.upper()}** (<@{p2}>)"
                )
                reveal_view = create_v2_card_view(
                    title=f"{EMOJI_GIFT} {outcome_title}",
                    description=reveal_desc,
                    footer=f"Giveaway ID: {giveaway_id} • Game Theory Results",
                    accent_color=color,
                )
                await channel.send(
                    content=f"<@{p1}> <@{p2}>",
                    view=reveal_view,
                    allowed_mentions=discord.AllowedMentions(users=True),
                )
            except Exception as e:
                logger.error(f"Error revealing Split or Steal outcome: {e}")

        # Send DMs to both players
        for p_id in (p1, p2):
            try:
                u_obj = await self.bot.fetch_user(p_id)
                if u_obj:
                    dm_res_view = create_v2_card_view(
                        title=f"Split or Steal Result • {prize}",
                        description=outcome_desc,
                        footer=f"Giveaway ID: {giveaway_id} • Dexel Bot",
                        accent_color=color,
                    )
                    await u_obj.send(view=dm_res_view)
            except Exception:
                pass

    async def handle_expired_split_steal(self, giveaway_id: int):
        """Called when a Split or Steal decision window expires without both submissions."""
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            return

        giveaway = await db.get_giveaway(giveaway_id)
        if not giveaway or giveaway["status"] != "decision_pending":
            return

        # Mark giveaway as decision_expired so it does not loop spam
        await db.set_giveaway_decision_expired(giveaway_id)
        updated_gaw = dict(await db.get_giveaway(giveaway_id))

        guild = self.bot.get_guild(giveaway["guild_id"])
        channel = guild.get_channel(giveaway["channel_id"]) if guild else None
        host_id = giveaway["host_id"]

        if channel:
            try:
                msg = await channel.fetch_message(giveaway["message_id"])
                cnt = await db.get_giveaway_entry_count(giveaway_id)
                expired_view = GiveawayView(giveaway_id, cnt, is_ended=True, giveaway=updated_gaw)
                await msg.edit(embed=None, view=expired_view)
            except Exception:
                pass

            color = discord.Color(updated_gaw.get("color")) if updated_gaw.get("color") else get_random_giveaway_color(giveaway_id)
            reroll_view = SplitOrStealRerollView(self, giveaway_id, host_id, accent_color=color)
            try:
                await channel.send(view=reroll_view)
            except Exception:
                pass

    async def reroll_split_steal_finalists(self, giveaway_id: int, guild: discord.Guild):
        """Rerolls 2 new finalists for a Split or Steal giveaway."""
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            return

        giveaway = await db.get_giveaway(giveaway_id)
        if not giveaway:
            return

        entries = await db.get_giveaway_entries(giveaway_id)
        pool = []
        for entry in entries:
            pool.extend([entry["user_id"]] * entry.get("ticket_count", 1))

        if len(set(pool)) < 2:
            return

        finalists = []
        while len(finalists) < 2 and pool:
            chosen = random.choice(pool)
            if chosen not in finalists:
                finalists.append(chosen)
                pool = [u for u in pool if u != chosen]

        now = datetime.now(timezone.utc)
        dur_secs = giveaway.get("decision_duration_seconds") or 86400
        decision_deadline = now + timedelta(seconds=dur_secs)

        await db.set_giveaway_decision_pending(giveaway_id, finalists, decision_deadline)
        updated_gaw = dict(await db.get_giveaway(giveaway_id))

        channel = guild.get_channel(giveaway["channel_id"]) if guild else None
        color = discord.Color(giveaway.get("color")) if giveaway.get("color") else get_random_giveaway_color(giveaway_id)
        if channel:
            if giveaway.get("message_id"):
                try:
                    msg = await channel.fetch_message(giveaway["message_id"])
                    cnt = await db.get_giveaway_entry_count(giveaway_id)
                    pending_view = GiveawayView(giveaway_id, cnt, giveaway=updated_gaw)
                    await msg.edit(embed=None, view=pending_view)
                except Exception:
                    pass

            dead_ts = int(decision_deadline.timestamp())
            reroll_desc = (
                f"New finalists have been drawn for **{giveaway['prize']}**!\n\n"
                f"Private decision prompts have been dispatched to your DMs. Lock in your secret choice before the new deadline expires!\n\n"
                f"{EMOJI_REPLYCONT} **New Finalists:** <@{finalists[0]}> & <@{finalists[1]}>\n"
                f"{EMOJI_REPLY} **New Deadline:** <t:{dead_ts}:F> (<t:{dead_ts}:R>)"
            )
            reroll_view = create_v2_card_view(
                title=f"{EMOJI_GIFT} Split or Steal — Finalists Rerolled",
                description=reroll_desc,
                footer=f"Giveaway ID: {giveaway_id} • Dexel Game Theory",
                accent_color=color,
            )
            await channel.send(
                content=f"<@{finalists[0]}> <@{finalists[1]}>",
                view=reroll_view,
                allowed_mentions=discord.AllowedMentions(users=True),
            )

        for f_id in finalists:
            other_id = finalists[1] if f_id == finalists[0] else finalists[0]
            try:
                u_obj = await self.bot.fetch_user(f_id)
                if u_obj:
                    dm_view = SplitOrStealDMView(
                        giveaway_id,
                        f_id,
                        self,
                        prize=giveaway["prize"],
                        guild_name=guild.name if guild else "the server",
                    )
                    await u_obj.send(view=dm_view)
            except Exception:
                pass

    async def pause_giveaway_internal(self, giveaway_id: int, guild_id: int) -> Tuple[bool, str]:
        """Pauses an active giveaway and updates message embed."""
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            return False, "Database unavailable."

        giveaway = await db.get_giveaway(giveaway_id)
        if not giveaway or giveaway["guild_id"] != guild_id:
            return False, f"Giveaway `{giveaway_id}` not found."

        if giveaway["status"] == "paused":
            return False, f"Giveaway `{giveaway_id}` is already paused."

        if giveaway["status"] != "active":
            return False, f"Giveaway `{giveaway_id}` is not active."

        now = datetime.now(timezone.utc)
        await db.pause_giveaway(giveaway_id, now)

        # Update message
        guild = self.bot.get_guild(guild_id)
        channel = guild.get_channel(giveaway["channel_id"]) if guild else None
        if channel:
            try:
                msg = await channel.fetch_message(giveaway["message_id"])
                cnt = await db.get_giveaway_entry_count(giveaway_id)
                updated_gaw = dict(await db.get_giveaway(giveaway_id))
                view = GiveawayView(giveaway_id, cnt, is_paused=True, giveaway=updated_gaw)
                await msg.edit(embed=None, view=view)
            except Exception as e:
                logger.warning(f"Could not update message for paused giveaway {giveaway_id}: {e}")

        return True, "Giveaway paused successfully."

    async def resume_giveaway_internal(self, giveaway_id: int, guild_id: int) -> Tuple[bool, str]:
        """Resumes a paused giveaway, dynamically adding the paused time to ends_at."""
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            return False, "Database unavailable."

        giveaway = await db.get_giveaway(giveaway_id)
        if not giveaway or giveaway["guild_id"] != guild_id:
            return False, f"Giveaway `{giveaway_id}` not found."

        if giveaway["status"] != "paused":
            return False, f"Giveaway `{giveaway_id}` is not paused."

        paused_at = giveaway.get("paused_at")
        now = datetime.now(timezone.utc)
        ends_at = giveaway["ends_at"]
        if ends_at.tzinfo is None:
            ends_at = ends_at.replace(tzinfo=timezone.utc)

        if paused_at:
            if paused_at.tzinfo is None:
                paused_at = paused_at.replace(tzinfo=timezone.utc)
            freeze_duration = max(timedelta(seconds=0), now - paused_at)
            new_ends_at = ends_at + freeze_duration
        else:
            new_ends_at = ends_at

        await db.resume_giveaway(giveaway_id, new_ends_at)

        # Update message
        guild = self.bot.get_guild(guild_id)
        channel = guild.get_channel(giveaway["channel_id"]) if guild else None
        if channel:
            try:
                msg = await channel.fetch_message(giveaway["message_id"])
                cnt = await db.get_giveaway_entry_count(giveaway_id)
                updated_gaw = dict(await db.get_giveaway(giveaway_id))
                view = GiveawayView(giveaway_id, cnt, is_paused=False, giveaway=updated_gaw)
                await msg.edit(embed=None, view=view)
            except Exception as e:
                logger.warning(f"Could not update message for resumed giveaway {giveaway_id}: {e}")

        return True, "Giveaway resumed successfully."

    # ==========================================
    # Slash Commands
    # ==========================================

    @app_commands.command(name="create", description="Launch interactive step-by-step giveaway creation")
    @command_cooldown(1, 3.0)
    @app_commands.describe(
        channel="Optional channel to host the giveaway in (Defaults to current channel)",
        ping_role="Optional role to ping upon launching the giveaway (e.g. @Giveaways)",
    )
    @app_commands.checks.has_permissions(manage_events=True)
    @require_bot_in_guild()
    async def giveaway_create(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        ping_role: Optional[discord.Role] = None,
    ):
        target_channel = channel or interaction.channel
        if not isinstance(target_channel, discord.TextChannel):
            await interaction.response.send_message("❌ Giveaways must be hosted in a text channel.", ephemeral=True)
            return

        modal = GiveawayInitialModal(self.bot, target_channel, ping_role=ping_role)
        await interaction.response.send_modal(modal)

    @app_commands.command(name="edit", description="Modify an active giveaway's properties")
    @command_cooldown(1, 3.0)
    @app_commands.describe(
        giveaway_id="ID of the giveaway to edit",
        prize="New prize description",
        add_duration="Add or subtract time (e.g. +30m, -1h, +1d)",
        winners="New winner count",
        max_participants="New max participants cap (0 to remove cap)",
        claim_info="New claim instructions",
    )
    @app_commands.checks.has_permissions(manage_events=True)
    @require_bot_in_guild()
    async def giveaway_edit(
        self,
        interaction: discord.Interaction,
        giveaway_id: int,
        prize: Optional[str] = None,
        add_duration: Optional[str] = None,
        winners: Optional[int] = None,
        max_participants: Optional[int] = None,
        claim_info: Optional[str] = None,
    ):
        await interaction.response.defer(ephemeral=True)
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        giveaway = await db.get_giveaway(giveaway_id)
        if not giveaway or giveaway["guild_id"] != interaction.guild_id:
            await interaction.followup.send(f"Giveaway `{giveaway_id}` not found.", ephemeral=True)
            return

        if giveaway["status"] not in ("active", "paused"):
            await interaction.followup.send(f"Giveaway `{giveaway_id}` is ended and cannot be edited.", ephemeral=True)
            return

        new_ends_at = None
        if add_duration:
            delta = parse_duration(add_duration)
            if not delta:
                await interaction.followup.send(
                    "❌ Invalid duration offset! Use formats like `+30m`, `-1h`, `+1d`.", ephemeral=True
                )
                return
            current_ends = giveaway["ends_at"]
            if current_ends.tzinfo is None:
                current_ends = current_ends.replace(tzinfo=timezone.utc)
            new_ends_at = current_ends + delta
            if new_ends_at <= datetime.now(timezone.utc):
                await interaction.followup.send("❌ Duration offset would cause the giveaway to end in the past.", ephemeral=True)
                return

        clear_max = False
        parsed_max = None
        if max_participants is not None:
            if max_participants <= 0:
                clear_max = True
            else:
                parsed_max = max_participants

        await db.edit_giveaway(
            giveaway_id=giveaway_id,
            prize=prize.strip() if prize else None,
            winner_count=winners if (winners and winners > 0) else None,
            ends_at=new_ends_at,
            max_participants=parsed_max,
            claim_info=claim_info.strip() if claim_info else None,
            clear_max_participants=clear_max,
        )

        # Update message
        guild = interaction.guild
        channel = guild.get_channel(giveaway["channel_id"]) if guild else None
        if channel:
            try:
                msg = await channel.fetch_message(giveaway["message_id"])
                cnt = await db.get_giveaway_entry_count(giveaway_id)
                updated_gaw = dict(await db.get_giveaway(giveaway_id))
                view = GiveawayView(giveaway_id, cnt, is_paused=(updated_gaw.get("status") == "paused"), giveaway=updated_gaw)
                await msg.edit(embed=None, view=view)
            except Exception as e:
                logger.warning(f"Could not update edited message {giveaway_id}: {e}")

        await interaction.followup.send(f"✅ Giveaway `{giveaway_id}` updated successfully!", ephemeral=True)

    @app_commands.command(name="pause", description="Pause an active giveaway to temporarily freeze entries")
    @command_cooldown(1, 3.0)
    @app_commands.describe(giveaway_id="ID of the giveaway to pause")
    @app_commands.checks.has_permissions(manage_events=True)
    @require_bot_in_guild()
    async def giveaway_pause(self, interaction: discord.Interaction, giveaway_id: int):
        await interaction.response.defer(ephemeral=True)
        success, msg = await self.pause_giveaway_internal(giveaway_id, interaction.guild_id)
        await interaction.followup.send(msg, ephemeral=True)

    @app_commands.command(name="resume", description="Resume a paused giveaway with timer compensation")
    @command_cooldown(1, 3.0)
    @app_commands.describe(giveaway_id="ID of the giveaway to resume")
    @app_commands.checks.has_permissions(manage_events=True)
    @require_bot_in_guild()
    async def giveaway_resume(self, interaction: discord.Interaction, giveaway_id: int):
        await interaction.response.defer(ephemeral=True)
        success, msg = await self.resume_giveaway_internal(giveaway_id, interaction.guild_id)
        await interaction.followup.send(msg, ephemeral=True)

    @app_commands.command(name="info", description="View analytics, entrant breakdown, and controls for a giveaway")
    @command_cooldown(1, 3.0)
    @app_commands.describe(giveaway_id="ID of the giveaway")
    @app_commands.checks.has_permissions(manage_events=True)
    @require_bot_in_guild()
    async def giveaway_info(self, interaction: discord.Interaction, giveaway_id: int) -> None:
        await interaction.response.defer(ephemeral=True)
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        giveaway = await db.get_giveaway(giveaway_id)
        if not giveaway or giveaway["guild_id"] != interaction.guild_id:
            await interaction.followup.send(f"Giveaway `{giveaway_id}` not found.", ephemeral=True)
            return

        entries_records = await db.get_giveaway_entries(giveaway_id)
        total_entrants = len(entries_records)
        total_tickets = sum(r["ticket_count"] for r in entries_records)
        avg_tickets = (total_tickets / total_entrants) if total_entrants > 0 else 0.0

        mult_dist = {}
        for r in entries_records:
            t = r["ticket_count"]
            mult_dist[t] = mult_dist.get(t, 0) + 1

        mult_lines = []
        keys = sorted(mult_dist.keys())
        for idx, t in enumerate(keys):
            prefix = EMOJI_REPLY if idx == len(keys) - 1 else EMOJI_REPLYCONT
            mult_lines.append(f"{prefix} **{t}x tickets:** {mult_dist[t]} entrant(s)")

        prize = giveaway["prize"]
        host_id = giveaway["host_id"]
        ends_at = giveaway["ends_at"]
        ts = int(ends_at.timestamp()) if isinstance(ends_at, datetime) else int(datetime.now(timezone.utc).timestamp())

        top_lines = []
        if entries_records:
            top_sorted = sorted(entries_records, key=lambda x: x["ticket_count"], reverse=True)[:5]
            for idx, e in enumerate(top_sorted):
                pct, _ = calculate_win_probability(e["ticket_count"], total_tickets, giveaway["winner_count"])
                prefix = EMOJI_REPLY if idx == len(top_sorted) - 1 else EMOJI_REPLYCONT
                top_lines.append(f"{prefix} <@{e['user_id']}> — **{e['ticket_count']} tickets** (`~{pct}%` chance)")

        color = discord.Color(giveaway.get("color")) if giveaway.get("color") else get_random_giveaway_color(giveaway_id)
        action_view = GiveawayInfoActionView(
            cog=self,
            giveaway_id=giveaway_id,
            status=giveaway["status"],
            prize=prize,
            host_id=host_id,
            channel_id=giveaway["channel_id"],
            ends_ts=ts,
            total_entrants=total_entrants,
            total_tickets=total_tickets,
            avg_tickets=avg_tickets,
            mult_lines=mult_lines,
            top_lines=top_lines,
            accent_color=color,
        )
        await interaction.followup.send(view=action_view, ephemeral=True)

    @app_commands.command(name="end", description="End an active giveaway early and pick winners")
    @command_cooldown(1, 3.0)
    @app_commands.describe(giveaway_id="ID of the giveaway to end")
    @app_commands.checks.has_permissions(manage_events=True)
    @require_bot_in_guild()
    async def giveaway_end(self, interaction: discord.Interaction, giveaway_id: int) -> None:
        await interaction.response.defer(ephemeral=True)
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        giveaway = await db.get_giveaway(giveaway_id)
        if not giveaway or giveaway["guild_id"] != interaction.guild_id:
            await interaction.followup.send(f"Giveaway `{giveaway_id}` not found.", ephemeral=True)
            return

        if giveaway["status"] in ("ended", "cancelled"):
            await interaction.followup.send(f"Giveaway `{giveaway_id}` is already ended.", ephemeral=True)
            return

        success, winners = await self.conclude_giveaway(giveaway_id)
        if success:
            color = discord.Color(giveaway.get("color")) if giveaway.get("color") else get_random_giveaway_color(giveaway_id)
            w_str = ", ".join(f"<@{w}>" for w in winners) if winners else "No valid entries"
            res_view = create_v2_card_view(
                f"{EMOJI_GIFT} Giveaway Concluded",
                f"Giveaway `{giveaway_id}` has been ended early.\n\n{EMOJI_REPLY} **Winners:** {w_str}",
                accent_color=color,
            )
            await interaction.followup.send(view=res_view, ephemeral=True)
        else:
            await interaction.followup.send(f"Failed to end giveaway `{giveaway_id}`.", ephemeral=True)

    @app_commands.command(name="reroll", description="Pick new winner(s) for an ended giveaway")
    @command_cooldown(1, 3.0)
    @app_commands.describe(
        giveaway_id="ID of the ended giveaway",
        winner_count="Number of new winners to draw (Default: 1)",
    )
    @app_commands.checks.has_permissions(manage_events=True)
    @require_bot_in_guild()
    async def giveaway_reroll(
        self, interaction: discord.Interaction, giveaway_id: int, winner_count: int = 1
    ) -> None:
        await interaction.response.defer()
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        giveaway = await db.get_giveaway(giveaway_id)
        if not giveaway or giveaway["guild_id"] != interaction.guild_id:
            await interaction.followup.send(f"Giveaway `{giveaway_id}` not found.", ephemeral=True)
            return

        if giveaway["status"] != "ended":
            await interaction.followup.send(
                f"Giveaway `{giveaway_id}` must be ended before rerolling.", ephemeral=True
            )
            return

        entries = await db.get_giveaway_entries(giveaway_id)
        if not entries:
            await interaction.followup.send("No participants found for this giveaway.", ephemeral=True)
            return

        raw_winners = giveaway.get("winners") or []
        if isinstance(raw_winners, str):
            try:
                raw_winners = json.loads(raw_winners)
            except Exception:
                raw_winners = []

        existing_winners = set(raw_winners)

        pool = []
        for entry in entries:
            u_id = entry["user_id"]
            if u_id not in existing_winners:
                t_cnt = entry.get("ticket_count", 1)
                pool.extend([u_id] * t_cnt)

        if not pool:
            await interaction.followup.send("No remaining eligible entries to reroll from.", ephemeral=True)
            return

        unique_remaining = list(set(pool))
        draw_count = min(winner_count, len(unique_remaining))
        new_winners = []
        while len(new_winners) < draw_count and pool:
            chosen = random.choice(pool)
            if chosen not in new_winners:
                new_winners.append(chosen)
                pool = [u for u in pool if u != chosen]

        updated_winners = list(existing_winners.union(new_winners))
        await db.end_giveaway(giveaway_id, "ended", updated_winners)

        color = discord.Color(giveaway.get("color")) if giveaway.get("color") else get_random_giveaway_color(giveaway_id)
        w_mentions = ", ".join(f"<@{w}>" for w in new_winners)
        reroll_view = create_v2_card_view(
            title=f"{EMOJI_GIFT} Giveaway Rerolled",
            description=f"**New Winner(s)** for giveaway `{giveaway_id}` ({giveaway['prize']}):\n{EMOJI_REPLY} {w_mentions}",
            accent_color=color,
        )
        await interaction.followup.send(view=reroll_view)

        guild = interaction.guild
        channel = guild.get_channel(giveaway["channel_id"]) if guild else None
        if channel:
            try:
                msg = await channel.fetch_message(giveaway["message_id"])
                updated_gaw = dict(await db.get_giveaway(giveaway_id))
                cnt = await db.get_giveaway_entry_count(giveaway_id)
                view = GiveawayView(giveaway_id, cnt, is_ended=True, winners=updated_winners, giveaway=updated_gaw)
                await msg.edit(embed=None, view=view)
            except Exception:
                pass

        claim_info = giveaway.get("claim_info") or "Contact the host to claim your prize."
        for w_id in new_winners:
            try:
                user = await self.bot.fetch_user(w_id)
                if user:
                    dm_desc = (
                        f"Congratulations! You won **{giveaway['prize']}** in **{guild.name if guild else 'the server'}**!\n\n"
                        f"{EMOJI_REPLYCONT} **Host:** <@{giveaway['host_id']}>\n"
                        f"{EMOJI_REPLY} **Claim Instructions:** {claim_info}"
                    )
                    dm_view = create_v2_card_view(
                        title=f"{EMOJI_GIFT} You Won a Reroll Giveaway!",
                        description=dm_desc,
                        accent_color=color,
                    )
                    await user.send(view=dm_view)
            except Exception:
                pass

    @app_commands.command(name="cancel", description="Cancel an active giveaway without drawing winners")
    @command_cooldown(1, 3.0)
    @app_commands.describe(giveaway_id="ID of the giveaway to cancel")
    @app_commands.checks.has_permissions(manage_events=True)
    @require_bot_in_guild()
    async def giveaway_cancel(self, interaction: discord.Interaction, giveaway_id: int) -> None:
        await interaction.response.defer(ephemeral=True)
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        giveaway = await db.get_giveaway(giveaway_id)
        if not giveaway or giveaway["guild_id"] != interaction.guild_id:
            await interaction.followup.send(f"Giveaway `{giveaway_id}` not found.", ephemeral=True)
            return

        if giveaway["status"] not in ("active", "paused", "decision_pending", "decision_expired"):
            await interaction.followup.send(f"Giveaway `{giveaway_id}` is not active.", ephemeral=True)
            return

        await db.end_giveaway(giveaway_id, "cancelled", [])

        guild = interaction.guild
        channel = guild.get_channel(giveaway["channel_id"]) if guild else None
        gaw_dict = dict(giveaway)
        gaw_dict["status"] = "cancelled"
        color = discord.Color(giveaway.get("color")) if giveaway.get("color") else get_random_giveaway_color(giveaway_id)
        if channel:
            try:
                msg = await channel.fetch_message(giveaway["message_id"])
                cnt = await db.get_giveaway_entry_count(giveaway_id)
                view = GiveawayView(giveaway_id, cnt, is_ended=True, winners=[], giveaway=gaw_dict)
                await msg.edit(embed=None, view=view)
            except Exception:
                pass

        cancelled_res = create_v2_card_view(
            "Giveaway Cancelled",
            f"Giveaway `{giveaway_id}` has been cancelled.",
            accent_color=color,
        )
        await interaction.followup.send(view=cancelled_res, ephemeral=True)

    @app_commands.command(name="list", description="List all active and paused giveaways in this server")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def giveaway_list(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        active_gaws = await db.get_active_giveaways(interaction.guild_id, include_paused=True, include_decision_pending=True)
        if not active_gaws:
            no_gaw_view = create_v2_card_view(
                title=f"{EMOJI_GIFT} Giveaways — {interaction.guild.name}",
                description="There are currently no active or paused giveaways in this server.",
            )
            await interaction.followup.send(view=no_gaw_view)
            return

        lines = []
        for i, gaw in enumerate(active_gaws):
            g_id = gaw["giveaway_id"]
            prize = gaw["prize"]
            ends_at = gaw["ends_at"]
            status = gaw["status"]
            g_type = gaw.get("giveaway_type", "standard")
            cnt = await db.get_giveaway_entry_count(g_id)

            if isinstance(ends_at, datetime):
                ts = int(ends_at.timestamp())
            else:
                ts = int(datetime.now(timezone.utc).timestamp())

            type_badge = " [Split & Steal]" if g_type == "split_or_steal" else ""
            if status == "paused":
                tag = "[PAUSED]"
            elif status == "decision_pending":
                tag = "[FINAL ROUND DECIDING]"
            elif status == "decision_expired":
                tag = "[DECISION EXPIRED - AWAITING REROLL]"
            else:
                tag = f"Ends <t:{ts}:R>"

            prefix = EMOJI_REPLY if i == len(active_gaws) - 1 else EMOJI_REPLYCONT
            lines.append(f"{prefix} **ID `{g_id}`:** **{prize}**{type_badge} | `{cnt} entries` | {tag}")

        list_view = create_v2_card_view(
            title=f"{EMOJI_GIFT} Active Giveaways — {interaction.guild.name}",
            description="\n".join(lines),
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=list_view)


async def setup(bot: commands.Bot):
    await bot.add_cog(Giveaway(bot))
