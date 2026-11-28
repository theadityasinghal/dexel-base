"""
cogs/giveaways/giveaway_ui.py — Giveaway cards, persistent buttons, panels and the create wizard.

Icons and result lines go through the theme wrappers below (utils/theme.py GIVEAWAY). Words stay plain:
"entries" are tickets, "members" are people. Dexel Base ships no giveaway pictures, so cards are text only.

Persistent buttons are DynamicItems keyed by the same custom_id templates the bot has always used
(gaw:enter:<id>, gaw:dm_leave:<id>:<user>, ...), so cards and DMs posted before keep working after a restart.
Each callback hands off to the cog ("giveaway"), which runs the gates and permissions.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import discord
from discord.ext import commands

from cogs.giveaways import logic
from utils import theme as _theme
from utils.icons import custom_emoji
from utils.theme import GIVEAWAY as THEME
from utils.ui import (
    ModernModal,
    ModernV2LayoutView,
    empty_hint,
    icon_button as _base_icon_button,
    nav_row,
)
from utils.modules.panel import SetupPanel
from utils.members import person_name

if TYPE_CHECKING:  # pragma: no cover
    from cogs.giveaways.giveaway import Giveaway

NO_PINGS = discord.AllowedMentions.none()
PANEL_TIMEOUT_S = 1800.0
CARD_TEXT_MAX = 3800

ACCENT_LIVE = 0xED4245
ACCENT_ENDED = 0xFFCC33
ACCENT_QUIET = 0x8C849C


# =============================================================================
# Theme wrappers
# =============================================================================


def host_mention(gaw: Dict[str, Any]) -> str:
    """The host as a mention, or a plain phrase when the host's data was erased (host_id is NULL)."""
    host = gaw.get("host_id")
    return f"<@{host}>" if host else "a former member"

def icon(name: str) -> Any:
    """Button icon (pixel sprite gb_<name>, else Dexel's white icon)."""
    return _theme.icon(THEME, name)


def text_icon(name: str) -> Any:
    """Icon inside text (pixel sprite g_<name>, else Dexel's grey icon)."""
    return _theme.text_icon(THEME, name)


def anim(name: str) -> Any:
    """Text emoji, animated when the theme has a moving one (ga_<name>); else the still pixel one."""
    if name in THEME.animated:
        return custom_emoji(f"{THEME.anim_prefix}{name}", text_icon(name))
    return text_icon(name)


def anim_icon(name: str) -> Any:
    """Button emoji, animated when available (Discord plays animated emojis on buttons too)."""
    if name in THEME.animated:
        return custom_emoji(f"{THEME.anim_prefix}{name}", icon(name))
    return icon(name)


def gemoji(word: str, animated: bool = False) -> Any:
    """A giveaway emoji by meaning ('winner', 'entries', ...), animated when asked and available."""
    return _theme.emoji(THEME, word, animated)


def tree(items: Sequence[str]) -> str:
    """Lines joined with pixel reply branches (the last one gets the closing branch)."""
    return _theme.tree(list(items), THEME)


def settings_grid(rows: Any) -> List[discord.ui.Item]:
    return _theme.settings_grid(rows, THEME)


def icon_button(label: Optional[str] = None, icon_name: Optional[str] = None,
                style: discord.ButtonStyle = discord.ButtonStyle.secondary, callback: Any = None,
                disabled: bool = False, custom_id: Optional[str] = None, url: Optional[str] = None) -> discord.ui.Button:
    return _base_icon_button(label, icon_name, style, callback, disabled, custom_id, url, theme=THEME)


def result_view(text: str, ok: bool = True) -> discord.ui.LayoutView:
    return _theme.result_view(text, ok, THEME)


async def send_result(interaction: discord.Interaction, text: str, ok: bool = True) -> None:
    """Separate ephemeral message saying what just happened (or why it didn't)."""
    await _theme.send_result(interaction, text, ok, THEME)


def loading() -> Any:
    """The working spinner (spinning pixel coin when uploaded)."""
    return _theme.loading(THEME)


def working_line(text: str) -> discord.ui.TextDisplay:
    return discord.ui.TextDisplay(f"{loading()} **{text}**")


def lock(view: discord.ui.LayoutView) -> discord.ui.LayoutView:
    """Disable every control while something runs, so nothing is pressed twice and the wait is visible."""
    for item in view.walk_children():
        if isinstance(item, (discord.ui.Button, discord.ui.Select)) and getattr(item, "url", None) is None:
            item.disabled = True
    return view


async def show_working(interaction: discord.Interaction, view: discord.ui.LayoutView) -> None:
    """Put the working state on the panel's own message right away (within Discord's 3 seconds)."""
    try:
        if interaction.response.is_done():
            await interaction.edit_original_response(view=view)
        else:
            await interaction.response.edit_message(view=view)
    except discord.HTTPException:
        if not interaction.response.is_done():
            try:
                await interaction.response.defer()
            except discord.HTTPException:
                pass


def _anim_button(button: discord.ui.Button, name: str) -> discord.ui.Button:
    if not button.disabled:
        button.emoji = anim_icon(name)
    return button


def coins(tickets: int) -> str:
    """A member's entries drawn as coins ('🪙🪙🪙', or '🪙 x12')."""
    return logic.coin_row(tickets, str(text_icon("coin")))


# =============================================================================
# Small helpers
# =============================================================================

def display_prize(gaw: Dict[str, Any]) -> str:
    """The prize as members should see it: censored per server setting."""
    prize = str(gaw.get("prize") or "Prize")
    guild_id = gaw.get("guild_id")
    if guild_id:
        try:
            from utils.censor import censor_text, get_cached_censor_mode

            mode = get_cached_censor_mode(guild_id)
            if mode != "off":
                prize = censor_text(prize, mode=mode)
        except Exception:
            pass
    return prize


def clean(text: Any, limit: int = 200) -> str:
    """Member-written text made safe to show in a card: no markdown tricks or mentions."""
    text = discord.utils.escape_markdown(discord.utils.escape_mentions(str(text or "")))
    text = re.sub(r"<(?=[@#])", "<​", text)
    return text[:limit].strip() or "?"


def accent_for(gaw: Optional[Dict[str, Any]]) -> discord.Color:
    """The card's accent follows its status: live red, ended gold, paused / scheduled / cancelled grey."""
    status = (gaw or {}).get("status", "active")
    if status in ("ended",):
        return discord.Color(ACCENT_ENDED)
    if status in ("paused", "cancelled", logic.SCHEDULED):
        return discord.Color(ACCENT_QUIET)
    return discord.Color(ACCENT_LIVE)


def json_list(value: Any) -> list:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return []
    return value if isinstance(value, list) else []


def json_dict(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return {}
    return value if isinstance(value, dict) else {}


def ts(dt: Any) -> int:
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    return int(datetime.now(timezone.utc).timestamp())


def cog_of(interaction: discord.Interaction) -> Optional["Giveaway"]:
    return interaction.client.get_cog("giveaway")  # type: ignore[return-value]


async def _cog_unavailable(interaction: discord.Interaction) -> None:
    await send_result(interaction, "Giveaways aren't available right now. Try again in a minute.", ok=False)


def card(title: str, body: str = "", gaw: Optional[Dict[str, Any]] = None, emoji: str = "gift",
         footer: Optional[str] = None, rows: Sequence[discord.ui.ActionRow] = (),
         image: Optional[str] = None) -> discord.ui.LayoutView:
    """A themed card: optional picture, '### <sprite> title', body, buttons, small footer."""
    view = ModernV2LayoutView(timeout=None)
    c = discord.ui.Container(accent_color=accent_for(gaw) if gaw else discord.Color(ACCENT_LIVE))
    if image:
        c.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{image}")))
    c.add_item(discord.ui.TextDisplay(f"### {anim(emoji)} {title}"[:300]))
    if body:
        c.add_item(discord.ui.TextDisplay(body[:CARD_TEXT_MAX]))
    for row in rows:
        if row is not None and row.children:
            c.add_item(row)
    if footer:
        c.add_item(discord.ui.TextDisplay(f"-# {footer}"))
    view.add_item(c)
    return view


def simple_card(title: str, body: str, gaw: Optional[Dict[str, Any]] = None) -> discord.ui.LayoutView:
    """Kept for older callers: a themed card without buttons."""
    return card(title, body, gaw)


def jump_url(gaw: Dict[str, Any]) -> Optional[str]:
    if gaw.get("message_id") and gaw.get("channel_id") and gaw.get("guild_id"):
        return f"https://discord.com/channels/{gaw['guild_id']}/{gaw['channel_id']}/{gaw['message_id']}"
    return None


def format_line(gaw: Dict[str, Any]) -> str:
    if gaw.get("giveaway_type") == logic.SPLIT_OR_STEAL:
        return "Split or Steal (2 finalists)"
    n = int(gaw.get("winner_count") or 1)
    return f"{n} winner{'s' if n != 1 else ''}"


# =============================================================================
# Pictures (none in Dexel Base; forks can return files here)
# =============================================================================

def art_status(status: str) -> str:
    """Statuses that share one picture."""
    if status in ("concluding", "resolving", "decision_pending"):
        return "concluding"
    return status


def banner_name(gaw: Dict[str, Any]) -> str:
    """File name of the card picture. It changes only when the picture would (prize or status), so an edit with
    the same name can keep the old upload."""
    key = f"{gaw.get('giveaway_id')}|{display_prize(gaw)}|{art_status(str(gaw.get('status', 'active')))}"
    return f"giveaway_{hashlib.sha1(key.encode()).hexdigest()[:10]}.png"


async def banner_file(gaw: Dict[str, Any]) -> Optional[discord.File]:
    """The card picture. Dexel Base draws none, so the card goes without it."""
    return None


async def picture(kind: str, *args: Any, filename: str, **kwargs: Any) -> Optional[discord.File]:
    """Any giveaway picture as a file. Dexel Base draws none, so callers send their card without it."""
    return None


# =============================================================================
# The giveaway card (main channel message)
# =============================================================================

def requirement_lines(gaw: Dict[str, Any]) -> List[str]:
    req: List[str] = []
    if gaw.get("required_role_id"):
        req.append(f"{text_icon('key')} Needs <@&{gaw['required_role_id']}>")
    if gaw.get("blocked_role_id"):
        req.append(f"{text_icon('ban')} <@&{gaw['blocked_role_id']}> can't enter")
    if (gaw.get("min_points") or 0) > 0:
        req.append(f"{text_icon('chart')} {gaw['min_points']} activity points (last 30 days)")
    if (gaw.get("min_account_age") or 0) > 0:
        req.append(f"{text_icon('clock')} Account {gaw['min_account_age']}+ days old")
    if (gaw.get("min_server_age") or 0) > 0:
        req.append(f"{text_icon('calendar')} In this server {gaw['min_server_age']}+ days")
    mults = logic.parse_multipliers(gaw.get("ticket_multipliers"))
    if mults:
        req.append(f"{anim('star')} Bonus entries: " + ", ".join(f"<@&{r}> {m}x" for r, m in mults.items()))
    return req


def build_card_container(gaw: Dict[str, Any], entry_count: int, *, banner: Optional[str] = None,
                         last_in: Optional[int] = None) -> discord.ui.Container:
    status = gaw.get("status", "active")
    is_ss = gaw.get("giveaway_type", logic.STANDARD) == logic.SPLIT_OR_STEAL
    end_ts = ts(gaw.get("ends_at"))
    winners = [int(w) for w in json_list(gaw.get("winners"))]
    cap = gaw.get("max_participants")
    members = f"{entry_count}" + (f" of {cap}" if cap else "")

    titles = {
        "paused": "paused",
        "concluding": "drawing winners",
        "decision_pending": "finalists are deciding",
        "resolving": "revealing the result",
        "ended": "ended",
        "cancelled": "cancelled",
    }
    tag = titles.get(status)
    title = f"### {anim('chestopen' if status == 'ended' else 'gift')} {display_prize(gaw)}" + (f" ({tag})" if tag else "")

    items = [f"Hosted by {host_mention(gaw)}"]
    if status in ("active", "paused"):
        items.append(format_line(gaw))
        items.append(f"Members: {members}")
        items.append(f"Ends <t:{end_ts}:R> (<t:{end_ts}:f>)" if status == "active" else "Timer paused by the host")
    elif status == "decision_pending":
        items.append("Finalists: " + (" and ".join(f"<@{w}>" for w in winners) or "being drawn"))
        items.append(f"Choices close <t:{ts(gaw.get('decision_deadline'))}:R>")
    elif status in ("concluding", "resolving"):
        items.append(f"Members: {entry_count}")
    elif status == "ended":
        items.append(f"Ended <t:{end_ts}:R> with {logic.members_word(entry_count)}")
        if winners:
            items.append(f"{anim('crown')} Won by " + ", ".join(f"<@{w}>" for w in winners))
        else:
            items.append("Nobody won this time" if is_ss else "No valid entries")
    elif status == "cancelled":
        items.append("Cancelled by the host. No winners were drawn.")

    body = [tree(items)]
    if status == "active" and gaw.get("ping_role_id"):
        body.insert(0, f"<@&{gaw['ping_role_id']}> a new giveaway is open.")
    if status == "active" and last_in:
        body.append(f"-# {gemoji('entries', animated=True)} Last in: <@{last_in}>")

    if status in ("active", "paused"):
        req = requirement_lines(gaw)
        if req:
            body.append("\n**Requirements**\n" + tree(req))
        if is_ss and status == "active":
            body.append("\n**How Split or Steal works**\n" + tree([
                "Both split: they share the prize.",
                "One steals: the stealer gets everything.",
                "Both steal: nobody wins.",
            ]))
        rules = [str(r) for r in json_list(gaw.get("custom_rules"))][: logic.RULES_MAX]
        if rules:
            body.append("\n**Rules**\n" + "\n".join(f"{i}. {clean(r, logic.RULE_LEN_MAX)}" for i, r in enumerate(rules, 1)))

    container = discord.ui.Container(accent_color=accent_for(gaw))
    if banner:
        container.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{banner}")))
    container.add_item(discord.ui.TextDisplay(title[:300]))
    container.add_item(discord.ui.TextDisplay("\n".join(body)[:CARD_TEXT_MAX]))
    return container


def build_giveaway_view(gaw: Dict[str, Any], entry_count: int, *, banner: Optional[str] = None,
                        last_in: Optional[int] = None) -> discord.ui.LayoutView:
    """The full card with its buttons. Button state is derived from the status, never from flags."""
    gid = int(gaw["giveaway_id"])
    status = gaw.get("status", "active")
    view = ModernV2LayoutView(timeout=None)
    container = build_card_container(gaw, entry_count, banner=banner, last_in=last_in)
    row = discord.ui.ActionRow()
    if status == "active":
        label, style, disabled = "Enter", discord.ButtonStyle.success, False
    elif status == "paused":
        label, style, disabled = "Paused", discord.ButtonStyle.secondary, True
    else:
        label, style, disabled = "Closed", discord.ButtonStyle.secondary, True
    row.add_item(EnterButton(gid, label=label, style=style, disabled=disabled))
    row.add_item(OddsButton(gid, disabled=status not in ("active", "paused")))
    row.add_item(ParticipantsButton(gid, entry_count))
    row.add_item(ManageButton(gid))
    container.add_item(row)
    container.add_item(discord.ui.TextDisplay(f"-# Giveaway ID: {gid}"))
    view.add_item(container)
    return view


# =============================================================================
# Persistent buttons (DynamicItem)
# =============================================================================

class _GiveawayButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gaw:_base:(?P<gid>[0-9]+)"):
    prefix = "_base"
    handler = ""
    moving = False          # use the animated emoji while the button can be pressed

    @classmethod
    def emoji_for(cls, name: str, disabled: bool) -> Any:
        return anim_icon(name) if cls.moving and not disabled else icon(name)

    def __init__(self, gid: int, *, label: Optional[str] = None, icon_name: Optional[str] = None,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary, disabled: bool = False) -> None:
        super().__init__(discord.ui.Button(custom_id=f"gaw:{self.prefix}:{gid}", label=label, style=style,
                                           disabled=disabled, emoji=self.emoji_for(icon_name, disabled) if icon_name else None))
        self.gid = gid

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str], /):
        return cls(int(match["gid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = cog_of(interaction)
        if cog is None:
            return await _cog_unavailable(interaction)
        await getattr(cog, self.handler)(interaction, self.gid)


class EnterButton(_GiveawayButton, template=r"gaw:enter:(?P<gid>[0-9]+)"):
    prefix, handler, moving = "enter", "handle_enter", True

    def __init__(self, gid: int, *, label: str = "Enter", style=discord.ButtonStyle.success, disabled: bool = False) -> None:
        super().__init__(gid, label=label, icon_name="coin", style=style, disabled=disabled)


class OddsButton(_GiveawayButton, template=r"gaw:odds:(?P<gid>[0-9]+)"):
    prefix, handler = "odds", "handle_odds"

    def __init__(self, gid: int, *, disabled: bool = False) -> None:
        super().__init__(gid, label="My odds", icon_name="chart", disabled=disabled)


class ParticipantsButton(_GiveawayButton, template=r"gaw:participants:(?P<gid>[0-9]+)"):
    prefix, handler = "participants", "handle_participants"

    def __init__(self, gid: int, count: Optional[int] = None) -> None:
        super().__init__(gid, label=f"Members ({count})" if count is not None else "Members", icon_name="users")


class ManageButton(_GiveawayButton, template=r"gaw:manage:(?P<gid>[0-9]+)"):
    """Opens the Manage panel for the host and staff (everyone else gets a short refusal)."""
    prefix, handler = "manage", "handle_manage"

    def __init__(self, gid: int) -> None:
        super().__init__(gid, label=None, icon_name="settings")
        self.item.label = None


class RerollButton(_GiveawayButton, template=r"gaw:reroll:(?P<gid>[0-9]+)"):
    """On the winners card: opens the reroll panel for the host and staff."""
    prefix, handler, moving = "reroll", "handle_reroll_button", True

    def __init__(self, gid: int) -> None:
        super().__init__(gid, label="Reroll", icon_name="dice")


class DMLeaveButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gaw:dm_leave:(?P<gid>[0-9]+):(?P<uid>[0-9]+)"):
    def __init__(self, gid: int, uid: int) -> None:
        super().__init__(discord.ui.Button(custom_id=f"gaw:dm_leave:{gid}:{uid}", label="Leave giveaway",
                                           style=discord.ButtonStyle.danger, emoji=icon("door")))
        self.gid, self.uid = gid, uid

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str], /):
        return cls(int(match["gid"]), int(match["uid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.uid:
            return await send_result(interaction, "This button belongs to someone else.", ok=False)
        cog = cog_of(interaction)
        if cog is None:
            return await _cog_unavailable(interaction)
        await cog.handle_leave(interaction, self.gid, from_dm=True)


class SplitStealButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gaw:ss_(?P<choice>split|steal):(?P<gid>[0-9]+):(?P<uid>[0-9]+)"):
    def __init__(self, gid: int, uid: int, choice: str) -> None:
        style = discord.ButtonStyle.success if choice == "split" else discord.ButtonStyle.danger
        super().__init__(discord.ui.Button(custom_id=f"gaw:ss_{choice}:{gid}:{uid}", label=choice.capitalize(),
                                           style=style, emoji=anim_icon(choice)))
        self.gid, self.uid, self.choice = gid, uid, choice

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str], /):
        return cls(int(match["gid"]), int(match["uid"]), match["choice"])

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.uid:
            return await send_result(interaction, "This choice belongs to someone else.", ok=False)
        cog = cog_of(interaction)
        if cog is None:
            return await _cog_unavailable(interaction)
        await cog.handle_split_steal_choice(interaction, self.gid, self.choice)


class LegacyRerollFinalistsButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gaw:ss_reroll:(?P<gid>[0-9]+)"):
    """Old 'Reroll finalists' buttons. Split or Steal no longer has rerolls."""

    def __init__(self, gid: int) -> None:
        super().__init__(discord.ui.Button(custom_id=f"gaw:ss_reroll:{gid}", label="Reroll finalists", disabled=True))
        self.gid = gid

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str], /):
        return cls(int(match["gid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await send_result(interaction, "Split or Steal giveaways can't be rerolled.", ok=False)


PERSISTENT_ITEMS = (EnterButton, OddsButton, ParticipantsButton, ManageButton, RerollButton, DMLeaveButton,
                    SplitStealButton, LegacyRerollFinalistsButton)


# =============================================================================
# Announcements in the channel (cards with pictures; mentions inside the card)
# =============================================================================

def build_winners_card(gaw: Dict[str, Any], winners: Sequence[int], *, image: Optional[str] = None,
                       reroll: bool = False, kept: Sequence[int] = (), note: str = "") -> discord.ui.LayoutView:
    gid = int(gaw["giveaway_id"])
    who = ", ".join(f"<@{w}>" for w in winners)
    if reroll:
        title, lead = "New winner" + ("s" if len(winners) != 1 else ""), f"{who} won **{display_prize(gaw)}** in a reroll."
    else:
        title, lead = "Congratulations", f"{who} won **{display_prize(gaw)}**."
    lines = [f"Hosted by {host_mention(gaw)}", "Winners: check your DMs for how to claim."]
    if kept:
        lines.insert(1, "Kept their win: " + ", ".join(f"<@{k}>" for k in kept))
    body = lead + (f" {note}" if note else "") + "\n" + tree(lines)
    row = discord.ui.ActionRow()
    url = jump_url(gaw)
    if url:
        row.add_item(icon_button("Jump to giveaway", "gift", url=url))
    if gaw.get("giveaway_type") != logic.SPLIT_OR_STEAL:
        row.add_item(RerollButton(gid))
    return card(title, body, gaw, emoji="crown", footer=f"Giveaway ID: {gid}", rows=[row], image=image)


def build_no_winner_card(gaw: Dict[str, Any], *, image: Optional[str] = None) -> discord.ui.LayoutView:
    gid = int(gaw["giveaway_id"])
    row = discord.ui.ActionRow()
    url = jump_url(gaw)
    if url:
        row.add_item(icon_button("Jump to giveaway", "gift", url=url))
    return card("No winner this time", f"The giveaway for **{display_prize(gaw)}** ended with no valid entries.",
                gaw, emoji="chestopen", footer=f"Giveaway ID: {gid}", rows=[row], image=image)


def build_finalists_card(gaw: Dict[str, Any], finalists: Sequence[int], deadline: datetime, *,
                         image: Optional[str] = None) -> discord.ui.LayoutView:
    gid = int(gaw["giveaway_id"])
    body = (f"<@{finalists[0]}> and <@{finalists[1]}> are the finalists for **{display_prize(gaw)}**.\n"
            + tree([f"Check your DMs and choose before <t:{ts(deadline)}:R>.", "Choices stay secret until both are in."]))
    return card("Split or Steal finalists", body, gaw, emoji="split", footer=f"Giveaway ID: {gid}", image=image)


def build_split_result_card(gaw: Dict[str, Any], outcome: str, p1: int, p2: int, c1: Optional[str], c2: Optional[str],
                            *, image: Optional[str] = None) -> discord.ui.LayoutView:
    gid = int(gaw["giveaway_id"])
    prize = display_prize(gaw)
    texts = {
        "both_split": f"<@{p1}> and <@{p2}> both chose split. They share **{prize}**.",
        "p1_steals": f"<@{p1}> stole and <@{p2}> split. <@{p1}> gets **{prize}**.",
        "p2_steals": f"<@{p2}> stole and <@{p1}> split. <@{p2}> gets **{prize}**.",
        "both_steal": f"<@{p1}> and <@{p2}> both stole. Nobody wins **{prize}**.",
        "no_decision": f"Time ran out before both finalists chose, so nobody wins **{prize}**.",
    }
    titles = {"both_split": "They shared it", "p1_steals": "Stolen", "p2_steals": "Stolen",
              "both_steal": "Both stole", "no_decision": "Time's up"}
    emojis = {"both_split": "split", "p1_steals": "steal", "p2_steals": "steal", "both_steal": "steal", "no_decision": "clock"}

    def choice(c: Optional[str]) -> str:
        return f"{text_icon(c)} {c.capitalize()}" if c else "No choice"

    body = texts[outcome] + "\n" + tree([f"<@{p1}>: {choice(c1)}", f"<@{p2}>: {choice(c2)}"])
    return card(titles[outcome], body, gaw, emoji=emojis[outcome], footer=f"Giveaway ID: {gid}", image=image)


SPLIT_ART_KIND = {"both_split": "split", "p1_steals": "stolen", "p2_steals": "stolen", "both_steal": "both_steal",
                  "no_decision": "timeout"}


def build_dm_failed_card(gaw: Dict[str, Any], users: Sequence[int], what: str) -> discord.ui.LayoutView:
    return card("Couldn't send a DM",
                f"{host_mention(gaw)} Dexel couldn't DM {', '.join(f'<@{u}>' for u in users)} {what}. Reach out to them yourself.",
                gaw, emoji="alert", footer=f"Giveaway ID: {gaw['giveaway_id']}")


# =============================================================================
# DM messages
# =============================================================================

def build_dm_receipt(gaw: Dict[str, Any], user_id: int, guild_name: str, tickets: int, bonus: str, pct: float, ratio: float) -> discord.ui.LayoutView:
    gid = int(gaw["giveaway_id"])
    end_ts = ts(gaw.get("ends_at"))
    items = [
        f"Prize: **{display_prize(gaw)}**",
        f"Server: {clean(guild_name, 100)} (<#{gaw.get('channel_id')}>)",
        f"Your entries: {coins(tickets)}" + (f" ({bonus})" if bonus else ""),
        f"Your odds right now: about {pct}%" + (f" (1 in {ratio})" if ratio else ""),
        f"Ends <t:{end_ts}:R>",
    ]
    row = discord.ui.ActionRow()
    row.add_item(DMLeaveButton(gid, user_id))
    return card("You're in", tree(items), gaw, emoji="coin", footer=f"Giveaway ID: {gid}", rows=[row])


def build_split_steal_dm(gaw: Dict[str, Any], user_id: int, guild_name: str) -> discord.ui.LayoutView:
    gid = int(gaw["giveaway_id"])
    dl = ts(gaw.get("decision_deadline"))
    body = (
        f"You're one of two finalists for **{display_prize(gaw)}** in **{clean(guild_name, 100)}**. Pick one. "
        "Your choice stays secret until both of you choose.\n"
        + tree([
            f"{text_icon('split')} **Split:** if you both split, you share the prize.",
            f"{text_icon('steal')} **Steal:** if the other splits, you get everything. If you both steal, nobody wins.",
            f"{text_icon('clock')} Choose before <t:{dl}:R>. If either of you doesn't choose in time, nobody wins.",
        ])
    )
    row = discord.ui.ActionRow()
    row.add_item(SplitStealButton(gid, user_id, "split"))
    row.add_item(SplitStealButton(gid, user_id, "steal"))
    return card("You're a Split or Steal finalist", body, gaw, emoji="split", footer=f"Giveaway ID: {gid}", rows=[row])


def build_winner_dm(gaw: Dict[str, Any], guild_name: str, *, reroll: bool = False,
                    image: Optional[str] = None) -> discord.ui.LayoutView:
    claim = (gaw.get("claim_info") or "").strip() or "Contact the host to claim your prize."
    body = (f"You won **{display_prize(gaw)}** in **{clean(guild_name, 100)}**" + (" in a reroll" if reroll else "") + ".\n"
            + tree([f"Host: {host_mention(gaw)}", f"How to claim: {claim}"]))
    row = discord.ui.ActionRow()
    url = jump_url(gaw)
    if url:
        row.add_item(icon_button("Jump to giveaway", "gift", url=url))
    return card("You won", body, gaw, emoji="crown", footer=f"Giveaway ID: {gaw.get('giveaway_id')}", rows=[row], image=image)


# =============================================================================
# Ephemeral panels for entrants
# =============================================================================

class _EntrantPanel(ModernV2LayoutView):
    def __init__(self, gid: int, user_id: int, accent: discord.Color) -> None:
        super().__init__(timeout=300.0)
        self.gid, self.user_id, self.accent = gid, user_id, accent

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await send_result(interaction, "This panel belongs to someone else.", ok=False)
            return False
        return True

    def _frame(self, title: str, body: str, buttons: Sequence[discord.ui.Button], emoji: str = "coin") -> None:
        self.clear_items()
        c = discord.ui.Container(accent_color=self.accent)
        c.add_item(discord.ui.TextDisplay(f"### {anim(emoji)} {title}"))
        c.add_item(discord.ui.TextDisplay(body[:CARD_TEXT_MAX]))
        if buttons:
            row = discord.ui.ActionRow()
            for b in buttons:
                row.add_item(b)
            c.add_item(row)
        c.add_item(discord.ui.TextDisplay(f"-# Giveaway ID: {self.gid}"))
        self.add_item(c)

    def _btn(self, label: str, style: discord.ButtonStyle, cb, icon_name: Optional[str] = None) -> discord.ui.Button:
        return icon_button(label, icon_name, style, cb)

    async def _leave(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=ConfirmLeaveView(self.gid, self.user_id, self.accent, self))

    async def _enter(self, interaction: discord.Interaction) -> None:
        cog = cog_of(interaction)
        if cog is None:
            return await _cog_unavailable(interaction)
        await cog.handle_enter(interaction, self.gid)

    async def _reenter(self, interaction: discord.Interaction) -> None:
        cog = cog_of(interaction)
        if cog is None:
            return await _cog_unavailable(interaction)
        await cog.handle_reenter(interaction, self.gid)


class EntryPanel(_EntrantPanel):
    """Shown after entering, after pressing Enter again, and for My odds."""

    def __init__(self, gid: int, user_id: int, accent: discord.Color, title: str, body: str, *, entered: bool,
                 can_enter: bool = True) -> None:
        super().__init__(gid, user_id, accent)
        if entered:
            buttons = [
                self._btn("Refresh my entries", discord.ButtonStyle.primary, self._reenter, "refresh"),
                self._btn("Leave", discord.ButtonStyle.danger, self._leave, "door"),
            ]
        else:
            buttons = [self._btn("Enter", discord.ButtonStyle.success, self._enter, "coin")] if can_enter else []
        self._frame(title, body, buttons, emoji="coin" if entered else "chart")


class ConfirmLeaveView(_EntrantPanel):
    def __init__(self, gid: int, user_id: int, accent: discord.Color, back: Optional[discord.ui.LayoutView] = None) -> None:
        super().__init__(gid, user_id, accent)
        self.back = back
        self._frame("Leave this giveaway?", "Your entries are removed. You can enter again while it's open.", [
            self._btn("Leave", discord.ButtonStyle.danger, self._confirm, "door"),
            self._btn("Keep my entry", discord.ButtonStyle.secondary, self._keep, "check"),
        ], emoji="door")

    async def _confirm(self, interaction: discord.Interaction) -> None:
        cog = cog_of(interaction)
        if cog is None:
            return await _cog_unavailable(interaction)
        await cog.handle_leave(interaction, self.gid, from_dm=False)

    async def _keep(self, interaction: discord.Interaction) -> None:
        if self.back is not None:
            await interaction.response.edit_message(view=self.back)
        else:
            await interaction.response.edit_message(view=card("You're still in", "Nothing changed.", emoji="coin"))


class ParticipantsPaginator(ModernV2LayoutView):
    """Pages through the members who entered, straight from the database."""

    PER_PAGE = 10

    def __init__(self, cog: "Giveaway", gid: int, user_id: int, total: int, accent: discord.Color) -> None:
        super().__init__(timeout=300.0)
        self.cog, self.gid, self.user_id, self.total, self.accent = cog, gid, user_id, total, accent
        self.page = 0
        self.max_pages = max(1, (total + self.PER_PAGE - 1) // self.PER_PAGE)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await send_result(interaction, "This list belongs to someone else. Press Members on the giveaway for your own.", ok=False)
            return False
        return True

    async def render(self) -> None:
        self.clear_items()
        rows = await self.cog.db.get_giveaway_entries_page(self.gid, self.page * self.PER_PAGE, self.PER_PAGE)
        c = discord.ui.Container(accent_color=self.accent)
        c.add_item(discord.ui.TextDisplay(f"### {anim('users')} Members ({self.total})"))
        if rows:
            start = self.page * self.PER_PAGE
            c.add_item(discord.ui.TextDisplay("\n".join(
                f"`{start + i}.` <@{r['user_id']}> {coins(r['ticket_count'])}" for i, r in enumerate(rows, 1)
            )))
        else:
            c.add_item(discord.ui.TextDisplay(empty_hint("No one has entered yet. Press Enter on the giveaway to be first.")))
        c.add_item(discord.ui.TextDisplay(f"-# Page {self.page + 1} of {self.max_pages}"))
        if self.max_pages > 1:
            c.add_item(nav_row(
                icon_button(None, "prev", callback=self._prev, disabled=self.page <= 0),
                icon_button(None, "forward", callback=self._next, disabled=self.page >= self.max_pages - 1),
            ))
        self.add_item(c)

    async def _prev(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        await self.render()
        await interaction.response.edit_message(view=self)

    async def _next(self, interaction: discord.Interaction) -> None:
        self.page = min(self.max_pages - 1, self.page + 1)
        await self.render()
        await interaction.response.edit_message(view=self)


# =============================================================================
# Generic pieces shared by the wizard and the Manage panel
# =============================================================================

class FieldsModal(ModernModal):
    """A modal of text fields; `on_done(interaction, {key: value})` does the rest.

    `fields` = (key, label, default, paragraph, max_length, required, placeholder)."""

    def __init__(self, title: str, fields: Sequence[Tuple[str, str, Optional[str], bool, int, bool, Optional[str]]],
                 on_done: Callable[[discord.Interaction, Dict[str, str]], Awaitable[None]]) -> None:
        super().__init__(title=title[:45])
        self.on_done = on_done
        self.inputs: Dict[str, discord.ui.TextInput] = {}
        for key, label, default, paragraph, max_length, required, placeholder in fields:
            box = discord.ui.TextInput(
                label=label[:45], default=(default or None) and str(default)[:4000], required=required,
                style=discord.TextStyle.paragraph if paragraph else discord.TextStyle.short,
                max_length=max_length, placeholder=(placeholder or None) and placeholder[:100],
            )
            self.inputs[key] = box
            self.add_item(box)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_done(interaction, {k: (v.value or "").strip() for k, v in self.inputs.items()})


class RolePickView(ModernV2LayoutView):
    """Pick one role (or clear it), then go back to the panel that opened this."""

    def __init__(self, owner: Any, title: str, hint: str, on_pick: Callable[[discord.Interaction, discord.Role], Awaitable[None]],
                 on_back: Callable[[discord.Interaction], Awaitable[None]],
                 on_clear: Optional[Callable[[discord.Interaction], Awaitable[None]]] = None, emoji: str = "role") -> None:
        super().__init__(timeout=600.0)
        self.owner = owner
        c = discord.ui.Container(accent_color=discord.Color(ACCENT_LIVE))
        c.add_item(discord.ui.TextDisplay(f"### {text_icon(emoji)} {title}\n{hint}"))
        sel = discord.ui.RoleSelect(placeholder="Pick a role", min_values=1, max_values=1)

        async def picked(interaction: discord.Interaction) -> None:
            role = interaction.guild.get_role(int(interaction.data["values"][0])) if interaction.guild else None
            if role is None:
                return await send_result(interaction, "That role no longer exists.", ok=False)
            await on_pick(interaction, role)

        sel.callback = picked
        c.add_item(nav_row(sel))
        c.add_item(nav_row(
            icon_button("Back", "return", callback=on_back),
            icon_button("Clear", "trash", callback=on_clear) if on_clear is not None else None,
        ))
        self.add_item(c)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.owner.interaction_check(interaction)


def normal_role_problem(role: discord.Role) -> Optional[str]:
    if role.is_default() or role.managed:
        return "Pick a normal role, not @everyone or a bot role."
    return None


def _int_or(value: str, default: int = 0) -> Optional[int]:
    value = (value or "").strip()
    if not value:
        return default
    return int(value) if value.isdigit() else None


def requirements_fields(min_points: int, account: int, server: int, rules: Sequence[str]):
    return [
        ("min_points", "Activity points needed (last 30 days)", str(min_points) if min_points else None, False, 7, False, "0 for none"),
        ("min_account_age", "Account age in days", str(account) if account else None, False, 4, False, "0 for none"),
        ("min_server_age", "Days in this server", str(server) if server else None, False, 4, False, "0 for none"),
        ("custom_rules", f"Rules (one per line, up to {logic.RULES_MAX})", "\n".join(rules) if rules else None, True,
         logic.RULES_MAX * (logic.RULE_LEN_MAX + 1), False, None),
    ]


def parse_requirements(values: Dict[str, str]) -> Optional[Tuple[int, int, int, List[str]]]:
    nums = [_int_or(values.get(k, "")) for k in ("min_points", "min_account_age", "min_server_age")]
    if any(v is None for v in nums):
        return None
    rules = [r.strip() for r in (values.get("custom_rules") or "").splitlines() if r.strip()]
    return nums[0], nums[1], nums[2], rules  # type: ignore[return-value]


# =============================================================================
# Host panels
# =============================================================================

class RerollPanel(ModernV2LayoutView):
    """Pick which winners already claimed (they keep their win); everyone else is replaced."""

    def __init__(self, cog: "Giveaway", gaw: Dict[str, Any], author_id: int, winner_names: Dict[int, str]) -> None:
        super().__init__(timeout=300.0)
        self.cog, self.gaw, self.author_id, self.names = cog, gaw, author_id, winner_names
        self.gid = int(gaw["giveaway_id"])
        self.winners = [int(w) for w in json_list(gaw.get("winners"))]
        self.keep: List[int] = []
        self.render()

    working: Optional[str] = None

    def render(self) -> None:
        self.clear_items()
        c = discord.ui.Container(accent_color=accent_for(self.gaw))
        if self.working:
            c.add_item(working_line(self.working))
        kept = ", ".join(self.names.get(k, f"User {k}") for k in self.keep) or "nobody"
        c.add_item(discord.ui.TextDisplay(
            f"### {anim('dice')} Reroll winners\n**{display_prize(self.gaw)}**\n"
            "Pick the winners who already claimed. They keep their win. Everyone else is replaced with a new winner.\n"
            + tree([f"Keeping: {clean(kept, 300)}"])
        ))
        if self.winners:
            sel = discord.ui.Select(
                placeholder="Who already claimed? (optional)",
                min_values=0,
                max_values=min(25, len(self.winners)),
                options=[discord.SelectOption(label=self.names.get(w, f"User {w}")[:100], value=str(w), default=w in self.keep)
                         for w in self.winners[:25]],
            )
            sel.callback = self._on_select
            c.add_item(nav_row(sel))
        c.add_item(nav_row(
            _anim_button(icon_button("Reroll everyone", "dice", discord.ButtonStyle.danger, self._reroll_all), "dice"),
            _anim_button(icon_button("Reroll the rest", "dice", discord.ButtonStyle.primary, self._reroll_rest,
                                     disabled=not self.winners), "dice"),
        ))
        self.add_item(c)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await send_result(interaction, "This panel belongs to someone else.", ok=False)
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction) -> None:
        self.keep = [int(v) for v in (interaction.data or {}).get("values", [])]
        self.render()
        await interaction.response.edit_message(view=self)

    async def _run(self, interaction: discord.Interaction, keep: List[int]) -> None:
        self.working = "Drawing new winners..."
        self.render()
        await show_working(interaction, lock(self))
        ok, msg, _new, _all = await self.cog.reroll_winners(self.gid, interaction.guild_id, keep, triggered_by=interaction.user.id)
        self.working = None
        if not ok:
            self.render()
            try:
                await interaction.edit_original_response(view=self)
            except discord.HTTPException:
                pass
        if ok:
            self.stop()
            await interaction.edit_original_response(view=card("Rerolled", msg, self.gaw, emoji="dice"))
        await send_result(interaction, msg if not ok else "Rerolled. The new winners are posted in the giveaway channel.", ok=ok)

    async def _reroll_all(self, interaction: discord.Interaction) -> None:
        await self._run(interaction, [])

    async def _reroll_rest(self, interaction: discord.Interaction) -> None:
        await self._run(interaction, self.keep)


STATUS_WORDS = {
    logic.SCHEDULED: "Scheduled", "active": "Live", "paused": "Paused", "concluding": "Drawing winners",
    "decision_pending": "Finalists deciding", "resolving": "Revealing the result", "ended": "Ended", "cancelled": "Cancelled",
}


class GiveawayManagePanel(ModernV2LayoutView):
    """One giveaway for its host and staff: Overview (home), Edit and Actions. Opened by the card's Manage button
    and `/giveaway info`; private, because it's opened from a public card. Every change re-renders the panel in
    place and sends a separate result message."""

    def __init__(self, cog: "Giveaway", gaw: Dict[str, Any], author_id: int, stats: Dict[str, Any],
                 image: Optional[str] = None) -> None:
        super().__init__(timeout=PANEL_TIMEOUT_S)
        self.cog, self.gaw, self.author_id, self.stats, self.image = cog, gaw, author_id, stats, image
        self.gid = int(gaw["giveaway_id"])
        self.page = "home"
        self.render()

    # --- data ---
    @staticmethod
    async def load_stats(cog: "Giveaway", gid: int) -> Dict[str, Any]:
        count, total = await cog.db.get_giveaway_pool_stats(gid)
        top = await cog.db.get_giveaway_top_entries(gid, 5)
        return {"count": count, "total": total, "top": [dict(t) for t in top]}

    async def reload(self) -> None:
        row = await self.cog.db.get_giveaway(self.gid)
        if row:
            self.gaw = dict(row)
        self.stats = await self.load_stats(self.cog, self.gid)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await send_result(interaction, "This panel belongs to someone else. Press Manage on the giveaway for your own.", ok=False)
            return False
        return True

    # --- rendering ---
    @property
    def status(self) -> str:
        return str(self.gaw.get("status"))

    @property
    def editable(self) -> bool:
        return self.status in logic.EDITABLE

    working: Optional[str] = None

    def render(self) -> None:
        self.clear_items()
        c = discord.ui.Container(accent_color=accent_for(self.gaw))
        if self.image:
            c.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{self.image}")))
        items = [i for i in getattr(self, f"page_{self.page}")() if i is not None]
        if self.working and items:
            items.insert(1, working_line(self.working))
        for item in items:
            c.add_item(item)
        c.add_item(discord.ui.TextDisplay(f"-# Giveaway ID: {self.gid}"))
        self.add_item(c)
        if self.working:
            lock(self)

    async def busy(self, interaction: discord.Interaction, text: str) -> None:
        """Show what is happening on the panel straight away; `done` clears it."""
        self.working = text
        self.render()
        await show_working(interaction, self)

    def header(self, page: Optional[str] = None) -> discord.ui.TextDisplay:
        title = f"Manage: {display_prize(self.gaw)}" + (f" ({page})" if page else "")
        return discord.ui.TextDisplay(f"### {text_icon('settings')} {title}"[:300])

    def home_button(self) -> discord.ui.Button:
        return icon_button("Home", "home", discord.ButtonStyle.primary, self._go_home)

    def page_home(self) -> List[Any]:
        g = self.gaw
        lines = [f"Status: {STATUS_WORDS.get(self.status, self.status)}", f"Host: {host_mention(g)}",
                 f"Channel: <#{g.get('channel_id')}>", format_line(g)]
        if self.status == logic.SCHEDULED and g.get("starts_at"):
            lines.append(f"Starts <t:{ts(g['starts_at'])}:R> (<t:{ts(g['starts_at'])}:f>), nothing is posted before")
        if self.status in ("active", logic.SCHEDULED):
            lines.append(f"Ends <t:{ts(g['ends_at'])}:R> (<t:{ts(g['ends_at'])}:f>)")
        lines.append(f"{logic.members_word(self.stats.get('count', 0))}, {logic.entries_word(self.stats.get('total', 0))}")
        items: List[Any] = [self.header(), discord.ui.TextDisplay(tree(lines))]
        top = self.stats.get("top") or []
        if top:
            wc = int(g.get("winner_count") or 1)
            total = self.stats.get("total", 0)
            items.append(discord.ui.TextDisplay("**Most entries**\n" + tree([
                f"<@{t['user_id']}> {coins(t['ticket_count'])} (about {logic.calculate_win_probability(t['ticket_count'], total, wc)[0]}%)"
                for t in top
            ])))
        url = jump_url(g)
        items.append(nav_row(
            icon_button("Edit", "edit", discord.ButtonStyle.primary if self.editable else discord.ButtonStyle.secondary,
                        lambda i: self.go(i, "edit"), disabled=not self.editable),
            icon_button("Actions", "list", callback=lambda i: self.go(i, "actions")),
            icon_button(None, "refresh", callback=self._refresh),
            icon_button(None, "gift", url=url) if url else None,
        ))
        return items

    def page_edit(self) -> List[Any]:
        g = self.gaw
        is_ss = g.get("giveaway_type") == logic.SPLIT_OR_STEAL
        scheduled = self.status == logic.SCHEDULED
        mults = logic.parse_multipliers(g.get("ticket_multipliers"))
        req = [l for l in requirement_lines(g) if "Needs" not in l and "can't enter" not in l and "Bonus" not in l]
        rules = json_list(g.get("custom_rules"))
        b = lambda key: icon_button(None, "edit", callback=lambda i: self._edit_field(i, key))  # noqa: E731
        rows = [
            ("Prize", f"**{display_prize(g)}**", b("prize")),
            ("Start time" if scheduled else "Time left",
             (f"Starts <t:{ts(g['starts_at'])}:f>, ends <t:{ts(g['ends_at'])}:f>" if scheduled and g.get("starts_at")
              else f"Ends <t:{ts(g['ends_at'])}:R>"), b("time")),
            ("Winners", "Split or Steal always has 2 finalists" if is_ss else str(g.get("winner_count") or 1),
             None if is_ss else b("winners")),
            ("Member limit", str(g.get("max_participants") or "No limit"), b("cap")),
            ("How winners claim", clean((g.get("claim_info") or "Contact the host to claim your prize.").strip(), 300), b("claim")),
            ("Required role", f"<@&{g['required_role_id']}>" if g.get("required_role_id") else "Anyone", b("required")),
            ("Blocked role", f"<@&{g['blocked_role_id']}>" if g.get("blocked_role_id") else "None", b("blocked")),
            ("Bonus entries", ", ".join(f"<@&{r}> {m}x" for r, m in mults.items()) or "None", b("bonus")),
            ("Requirements and rules", "\n".join(req + [f"{len(rules)} rule{'s' if len(rules) != 1 else ''}"] if rules else req) or "None",
             b("requirements")),
        ]
        if scheduled:
            rows.insert(5, ("Ping at start", f"<@&{g['ping_role_id']}>" if g.get("ping_role_id") else "Nobody", b("ping")))
        items: List[Any] = [self.header("Edit")]
        if not self.editable:
            items.append(discord.ui.TextDisplay(empty_hint("Only scheduled, live or paused giveaways can be edited.")))
        else:
            items += settings_grid(rows)
        items.append(nav_row(self.home_button()))
        return items

    def page_actions(self) -> List[Any]:
        s = self.status
        is_ss = self.gaw.get("giveaway_type") == logic.SPLIT_OR_STEAL
        lines, buttons = [], []
        if s == "active":
            lines.append("Pause freezes the timer and stops new entries until you resume.")
            buttons.append(icon_button("Pause", "pause", callback=lambda i: self._action(i, "pause")))
        if s == "paused":
            buttons.append(icon_button("Resume", "play", discord.ButtonStyle.success, lambda i: self._action(i, "resume")))
        if s in ("active", "paused", "decision_pending"):
            lines.append("End now draws the winners right away.")
            buttons.append(icon_button("End now", "stop", discord.ButtonStyle.primary, lambda i: self._action(i, "end")))
        if s == "ended" and not is_ss:
            lines.append("Reroll replaces winners who didn't claim.")
            buttons.append(icon_button("Reroll", "dice", discord.ButtonStyle.primary, self._reroll))
        if s in ("active", "paused", "decision_pending", logic.SCHEDULED):
            lines.append("Cancel stops it without drawing anyone." + (" Nothing was posted yet." if s == logic.SCHEDULED else ""))
            buttons.append(icon_button("Cancel giveaway", "close", discord.ButtonStyle.danger, self._cancel))
        items: List[Any] = [self.header("Actions")]
        items.append(discord.ui.TextDisplay(tree(lines) if lines else empty_hint("Nothing left to do: this giveaway is finished.")))
        if buttons:
            items.append(nav_row(*buttons[:5]))
        items.append(nav_row(self.home_button()))
        return items

    # --- navigation ---
    async def _show(self, interaction: discord.Interaction) -> None:
        self.render()
        try:
            if interaction.response.is_done():
                await interaction.edit_original_response(view=self)
            else:
                await interaction.response.edit_message(view=self)
        except discord.HTTPException:
            pass

    async def go(self, interaction: discord.Interaction, page: str) -> None:
        self.page = page
        await self._show(interaction)

    async def _go_home(self, interaction: discord.Interaction) -> None:
        await self.go(interaction, "home")

    async def _refresh(self, interaction: discord.Interaction) -> None:
        await self.busy(interaction, "Refreshing...")
        await self.reload()
        self.working = None
        await self._show(interaction)

    async def done(self, interaction: discord.Interaction, ok: bool, text: str) -> None:
        await self.reload()
        self.working = None
        await self._show(interaction)
        await send_result(interaction, text, ok)

    # --- actions ---
    async def _action(self, interaction: discord.Interaction, action: str) -> None:
        keys = {"pause": "giveaway pause", "resume": "giveaway resume", "end": "giveaway end"}
        ok, reason = self.cog._can_manage(interaction.user, self.gaw, keys[action])
        if not ok:
            return await send_result(interaction, reason, ok=False)
        await self.busy(interaction, {"pause": "Pausing...", "resume": "Resuming...", "end": "Drawing the winners..."}[action])
        ok, msg = await self.cog.run_host_action(action, self.gid, interaction.guild_id, triggered_by=interaction.user.id)
        await self.done(interaction, ok, msg)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        ok, reason = self.cog._can_manage(interaction.user, self.gaw, "giveaway cancel")
        if not ok:
            return await send_result(interaction, reason, ok=False)
        from utils.ui import confirm_in_place

        if not await confirm_in_place(interaction, f"Cancel the giveaway for **{display_prize(self.gaw)}**? Nobody wins.",
                                      confirm_label="Cancel giveaway", timeout=300.0):
            self.render()
            return await interaction.edit_original_response(view=self)
        await self.busy(interaction, "Cancelling...")
        ok, msg = await self.cog.cancel_giveaway(self.gid, interaction.guild_id)
        await self.done(interaction, ok, msg)

    async def _reroll(self, interaction: discord.Interaction) -> None:
        ok, reason = self.cog._can_manage(interaction.user, self.gaw, "giveaway reroll")
        if not ok:
            return await send_result(interaction, reason, ok=False)
        names = {}
        for w in json_list(self.gaw.get("winners")):
            names[int(w)] = person_name(self.cog.bot, interaction.guild, w)
        await interaction.response.send_message(view=RerollPanel(self.cog, self.gaw, interaction.user.id, names), ephemeral=True)

    # --- edits ---
    async def _save(self, interaction: discord.Interaction, **changes: Any) -> None:
        ok, reason = self.cog._can_manage(interaction.user, self.gaw, "giveaway edit")
        if not ok:
            return await send_result(interaction, reason, ok=False)
        await self.busy(interaction, "Saving...")
        ok, msg = await self.cog.edit_giveaway_fields(self.gaw, editor=interaction.user, **changes)
        await self.done(interaction, ok, msg)

    async def _back_here(self, interaction: discord.Interaction) -> None:
        await self._show(interaction)

    async def _edit_field(self, interaction: discord.Interaction, key: str) -> None:
        g = self.gaw
        if key in ("required", "blocked", "ping"):
            col = {"required": "required_role_id", "blocked": "blocked_role_id", "ping": "ping_role_id"}[key]
            names = {"required": ("Required role", "**Only members with this role can enter.**", "key"),
                     "blocked": ("Blocked role", "**Members with this role can't enter.**", "ban"),
                     "ping": ("Ping at start", "**This role is pinged when the giveaway starts.**", "bell")}[key]

            async def pick(i: discord.Interaction, role: discord.Role) -> None:
                if key != "ping":
                    problem = normal_role_problem(role)
                    if problem:
                        return await send_result(i, problem, ok=False)
                await self._save(i, roles={col: role.id})

            async def clear(i: discord.Interaction) -> None:
                await self._save(i, roles={col: None})

            return await interaction.response.edit_message(view=RolePickView(
                self, names[0], names[1], pick, self._back_here, clear if g.get(col) else None, emoji=names[2]))
        if key == "bonus":
            return await interaction.response.edit_message(view=self._bonus_view())

        async def submit(i: discord.Interaction, values: Dict[str, str]) -> None:
            if key == "prize":
                await self._save(i, prize=values["prize"])
            elif key == "claim":
                await self._save(i, claim_info=values["claim"])
            elif key == "winners":
                n = _int_or(values["winners"], 0)
                if not n:
                    return await send_result(i, f"Use a whole number from {logic.WINNERS_MIN} to {logic.WINNERS_MAX}.", ok=False)
                await self._save(i, winners=n)
            elif key == "cap":
                n = _int_or(values["cap"], 0)
                if n is None:
                    return await send_result(i, "Use a whole number, or leave it empty for no limit.", ok=False)
                await self._save(i, max_participants=n)
            elif key == "time":
                await self._save(i, add_duration=values.get("add") or None, starts=values.get("start") or None)
            elif key == "requirements":
                parsed = parse_requirements(values)
                if parsed is None:
                    return await send_result(i, "Use whole numbers for points and days.", ok=False)
                pts, acc, srv, rules = parsed
                await self._save(i, min_points=pts, min_account_age=acc, min_server_age=srv, custom_rules=rules)

        claim_default = (g.get("claim_info") or "").strip() or None
        fields = {
            "prize": ("Prize", [("prize", "Prize", g.get("prize"), False, logic.PRIZE_MAX, True, None)]),
            "claim": ("How winners claim", [("claim", "How winners claim (sent to winners)", claim_default, True,
                                            logic.CLAIM_INFO_MAX, True, "Open a ticket within 24 hours.")]),
            "winners": ("Winners", [("winners", f"Winners ({logic.WINNERS_MIN}-{logic.WINNERS_MAX})",
                                     str(g.get("winner_count") or 1), False, 2, True, None)]),
            "cap": ("Member limit", [("cap", "Most members who can enter", str(g.get("max_participants") or "") or None,
                                      False, 7, False, "Empty for no limit. It ends when full.")]),
            "requirements": ("Requirements and rules", requirements_fields(
                g.get("min_points") or 0, g.get("min_account_age") or 0, g.get("min_server_age") or 0,
                [str(r) for r in json_list(g.get("custom_rules"))])),
        }
        if key == "time":
            boxes = [("add", "Add or remove time (+30m, -1h, +1d)", None, False, 20, self.status != logic.SCHEDULED, "+1h")]
            if self.status == logic.SCHEDULED:
                boxes.insert(0, ("start", "New start time (in 3h, sat 20:00, now)", None, False, 40, False, "in 2h"))
            fields["time"] = ("Change time", boxes)
        title, boxes = fields[key]
        await interaction.response.send_modal(FieldsModal(title, boxes, submit))

    def _bonus_view(self) -> discord.ui.LayoutView:
        mults = logic.parse_multipliers(self.gaw.get("ticket_multipliers"))

        async def pick(i: discord.Interaction, role: discord.Role) -> None:
            problem = normal_role_problem(role)
            if problem:
                return await send_result(i, problem, ok=False)

            async def submit(i2: discord.Interaction, values: Dict[str, str]) -> None:
                v = _int_or(values["value"], 0) or 0
                new = dict(mults)
                if v <= 1:
                    new.pop(str(role.id), None)
                else:
                    new[str(role.id)] = v
                await self._save(i2, ticket_multipliers=new)

            await i.response.send_modal(FieldsModal("Bonus entries", [
                ("value", f"Entries for {role.name}"[:45], str(mults.get(str(role.id), 2)), False, 2, True,
                 f"{logic.MULTIPLIER_MIN}-{logic.MULTIPLIER_MAX}, or 1 to remove")], submit))

        async def clear(i: discord.Interaction) -> None:
            await self._save(i, ticket_multipliers={})

        current = ", ".join(f"<@&{r}> {m}x" for r, m in mults.items()) or "None yet"
        return RolePickView(
            self, "Bonus entries",
            f"**Members with these roles get extra entries** ({logic.MULTIPLIER_MIN}x to {logic.MULTIPLIER_MAX}x). "
            f"If someone has several, the highest counts.\n{tree([f'Now: {current}'])}",
            pick, self._back_here, clear if mults else None, emoji="star")


# Older name: /giveaway info used to open a stats-only InfoPanel.
InfoPanel = GiveawayManagePanel


# =============================================================================
# /giveaway setup
# =============================================================================

class GiveawaySetupPanel(SetupPanel):
    """/giveaway setup on the setup toolkit: on/off, what's running and upcoming, and how giveaways work."""

    module = "giveaways"
    title = "Giveaways"
    theme = THEME
    about = (
        "Start one with `/giveaway create`: the prize, how long it runs, how many win, and when it starts.",
        "Members press Enter on the giveaway post. Roles can give bonus entries or be required.",
        "When time runs out Dexel draws the winners, posts them and DMs them how to claim.",
        "The host presses the gear on the post to edit, pause, end early, cancel or reroll.",
        "`/giveaway list` shows everything running to anyone.",
    )

    def __init__(self, bot: Any, author_id: int, guild: discord.Guild, cfg: Dict[str, Any],
                 running: Optional[List[Dict[str, Any]]] = None, entries: Optional[Dict[int, int]] = None,
                 upcoming: Optional[List[Dict[str, Any]]] = None, image: Optional[str] = None):
        self.running: List[Dict[str, Any]] = list(running or [])
        self.upcoming: List[Dict[str, Any]] = list(upcoming or [])
        self.entries: Dict[int, int] = dict(entries or {})
        self.image = image
        self.list_page = 0
        super().__init__(bot, author_id, guild, cfg)

    @staticmethod
    async def _load_running(bot: Any, guild_id: int):
        db = _panel_db(bot)
        rows = [dict(r) for r in await db.get_active_giveaways(guild_id, include_paused=True, include_decision_pending=True)]
        counts = await db.get_giveaway_entry_counts([r["giveaway_id"] for r in rows]) if rows else {}
        upcoming = [dict(r) for r in await db.get_scheduled_giveaways(guild_id)] if hasattr(db, "get_scheduled_giveaways") else []
        return rows, counts, upcoming

    @classmethod
    async def open(cls, interaction: discord.Interaction, bot: Any) -> "GiveawaySetupPanel":
        # Answer first ("Dexel is thinking..."): the lists and the picture can take a moment.
        if not interaction.response.is_done():
            await interaction.response.defer(thinking=True)
        cfg = await _panel_db(bot).get_module_config(cls.module, interaction.guild.id)
        running, counts, upcoming = await cls._load_running(bot, interaction.guild.id)
        file = await picture("strip", "setup", interaction.guild.name, "Run giveaways in this server",
                             filename="giveaways_setup.png")
        panel = cls(bot, interaction.user.id, interaction.guild, cfg, running, counts, upcoming,
                    file.filename if file else None)
        panel.message = await interaction.followup.send(view=panel, allowed_mentions=NO_PINGS, wait=True,
                                                        **({"file": file} if file else {}))
        return panel

    def banner(self) -> Optional[discord.ui.Item]:
        if not self.image:
            return None
        return discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{self.image}"))

    def header(self, status: str, page: Optional[str] = None) -> discord.ui.Item:
        title = f"{self.title} Setup" + (f": {page}" if page else "")
        return discord.ui.TextDisplay(f"## {anim('gift')} {title}\n{status}")

    async def reload(self) -> None:
        await super().reload()
        self.running, self.entries, self.upcoming = await self._load_running(self.bot, self.guild.id)

    def _count(self, status: str) -> int:
        return sum(1 for g in self.running if g.get("status") == status)

    def status(self) -> str:
        active, paused, deciding = self._count("active"), self._count("paused"), self._count("decision_pending")
        parts = [f"{active} running", f"{paused} paused"]
        if deciding:
            parts.append(f"{deciding} waiting on finalists")
        if self.upcoming:
            parts.append(f"{len(self.upcoming)} upcoming")
        counts = ", ".join(parts)
        if not self.cfg.get("enabled"):
            if self.running or self.upcoming:
                return f"**Giveaways are off.** {counts}. No winners are drawn and nothing starts until you turn giveaways back on."
            return "**Giveaways are off.** Turn them on to run giveaways and draw winners."
        if not self.running and not self.upcoming:
            return "**Giveaways are on.** Nothing is running. Start one with `/giveaway create`."
        return f"**Giveaways are on.** {counts}."

    def home_buttons(self) -> List[Optional[discord.ui.Item]]:
        busy = bool(self.running or self.upcoming)
        return [
            self.page_button("Giveaways", "gift", "giveaways",
                             discord.ButtonStyle.primary if busy else discord.ButtonStyle.secondary),
            self.gate_button(),
        ]

    def page_home(self) -> List[Any]:
        # No 1-click row: the target stage is only "turn giveaways on", which Turn on already does.
        return [
            self.header(self.status()),
            self.about_block(),
            discord.ui.Separator(visible=True),
            nav_row(*self.home_buttons()),
        ]

    def page_settings(self) -> List[Any]:
        # Giveaways keep their settings per giveaway; the list is the closest thing to settings.
        return self.page_giveaways()

    def _line(self, g: Dict[str, Any]) -> str:
        gid = g["giveaway_id"]
        prize = display_prize(g)
        url = jump_url({**g, "guild_id": self.guild.id})
        if url:
            prize = f"[{prize}]({url})"
        if g["status"] == logic.SCHEDULED:
            tag = f"starts <t:{ts(g.get('starts_at'))}:R>"
        elif g["status"] == "paused":
            tag = "paused"
        elif g["status"] == "decision_pending":
            tag = "finalists deciding"
        else:
            tag = f"ends <t:{ts(g['ends_at'])}:R>"
        extra = "" if g["status"] == logic.SCHEDULED else f", {logic.members_word(self.entries.get(gid, 0))}"
        return f"**{gid}:** {prize}{extra}, {tag}"

    PAGE_SIZE = 10

    def page_giveaways(self) -> List[Any]:
        rows = self.running + self.upcoming
        pages = max(1, (len(rows) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.list_page = min(self.list_page, pages - 1)
        shown = rows[self.list_page * self.PAGE_SIZE:(self.list_page + 1) * self.PAGE_SIZE]
        items: List[Any] = []
        if rows:
            status = (f"**{len(self.running)} in progress, {len(self.upcoming)} upcoming.** "
                      "Open one to edit it, pause it, end it or cancel it.")
            items.append(self.header(status, page="Giveaways"))
            live = [self._line(g) for g in shown if g["status"] != logic.SCHEDULED]
            soon = [self._line(g) for g in shown if g["status"] == logic.SCHEDULED]
            if live:
                items.append(discord.ui.TextDisplay(f"**{text_icon('gift')} Running**\n" + tree(live)))
            if soon:
                items.append(discord.ui.TextDisplay(f"**{text_icon('calendar')} Upcoming** (not posted yet)\n" + tree(soon)))
        else:
            items += [self.header("**Nothing is running.** Start a giveaway with `/giveaway create`.", page="Giveaways"),
                      discord.ui.TextDisplay(empty_hint("Running, paused and upcoming giveaways show up here with a link to each post."))]
        items.append(discord.ui.Separator(visible=True))
        if shown:
            select = discord.ui.Select(
                placeholder="Open a giveaway",
                options=[discord.SelectOption(label=f"{g['giveaway_id']}: {display_prize(g)}"[:100], value=str(g["giveaway_id"]),
                                              description=STATUS_WORDS.get(g["status"], g["status"])[:100])
                         for g in shown[:25]],
            )
            select.callback = self._on_open
            items.append(nav_row(select))
        extra = [icon_button(None, "refresh", callback=self.refresh)]
        if pages > 1:
            extra = [icon_button(None, "prev", callback=self._prev, disabled=self.list_page <= 0),
                     icon_button(None, "forward", callback=self._next, disabled=self.list_page >= pages - 1), *extra]
        items.append(self.nav_row(*extra))
        return items

    async def _prev(self, interaction: discord.Interaction) -> None:
        self.list_page = max(0, self.list_page - 1)
        self.render()
        await self._edit(interaction)

    async def _next(self, interaction: discord.Interaction) -> None:
        self.list_page += 1
        self.render()
        await self._edit(interaction)


    async def _on_open(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values", [])
        cog = self.bot.get_cog("giveaway")
        if not values or cog is None:
            await send_result(interaction, "Giveaways aren't loaded right now. Try again in a moment.", ok=False)
            return
        await cog.open_manage_panel(interaction, int(values[0]))


def _panel_db(bot: Any) -> Any:
    from utils.modules.panel import _get_db

    return _get_db(bot)


# =============================================================================
# Creation wizard
# =============================================================================

class GiveawayInitialModal(ModernModal):
    def __init__(self, cog: "Giveaway", channel: discord.TextChannel, ping_role: Optional[discord.Role]) -> None:
        super().__init__(title="Create a giveaway")
        self.cog, self.channel, self.ping_role = cog, channel, ping_role
        self.prize = discord.ui.TextInput(label="Prize", placeholder="Discord Nitro (1 month)", required=True, max_length=logic.PRIZE_MAX)
        self.duration = discord.ui.TextInput(label="How long it runs (30m, 2h, 1d)", placeholder="1d", required=True, max_length=20)
        self.winners = discord.ui.TextInput(label=f"Winners (1-{logic.WINNERS_MAX})", default="1", required=True, max_length=2)
        self.start = discord.ui.TextInput(label="Starts (now, in 3h, sat 20:00)", default="now", required=False, max_length=40)
        self.claim_info = discord.ui.TextInput(
            label="How winners claim (sent to winners)", placeholder="Open a ticket within 24 hours.",
            default="Contact the host to claim your prize.", style=discord.TextStyle.paragraph,
            required=False, max_length=logic.CLAIM_INFO_MAX,
        )
        for item in (self.prize, self.duration, self.winners, self.start, self.claim_info):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        delta = logic.parse_duration(self.duration.value)
        winners = _int_or(self.winners.value, 1)
        params = logic.GiveawayParams(
            prize=self.prize.value,
            duration_s=int(delta.total_seconds()) if delta else 0,
            winner_count=winners or 0,
            claim_info=self.claim_info.value or "",
        )
        errors = logic.validate_params(params)
        ok, starts_at = logic.parse_start(self.start.value, await self.cog.user_tz(interaction.user.id))
        if not ok:
            errors.append("Write the start like `now`, `in 3h` or `sat 20:00`.")
        elif logic.start_problem(starts_at):
            errors.append(logic.start_problem(starts_at))
        if errors:
            return await send_result(interaction, "Check these:\n" + tree(errors), ok=False)
        await interaction.response.defer(thinking=True)
        view = GiveawaySetupView(self.cog, self.channel, interaction.user, params, self.ping_role, starts_at)  # type: ignore[arg-type]
        file = await picture("strip", "create", params.prize, "Not posted yet", filename="giveaway_new.png")
        view.image = file.filename if file else None
        view.build()
        view.message = await interaction.followup.send(view=view, allowed_mentions=NO_PINGS, wait=True,
                                                       **({"file": file} if file else {}))


class GiveawaySetupView(ModernV2LayoutView):
    """Public draft before launch (only the host can use it)."""

    def __init__(self, cog: "Giveaway", channel: discord.TextChannel, host: discord.Member, params: logic.GiveawayParams,
                 ping_role: Optional[discord.Role], starts_at: Optional[datetime] = None) -> None:
        super().__init__(timeout=900.0)
        self.cog, self.channel, self.host, self.p, self.ping_role = cog, channel, host, params, ping_role
        self.starts_at = starts_at
        self.required_role: Optional[discord.Role] = None
        self.blocked_role: Optional[discord.Role] = None
        self.image: Optional[str] = None
        self._launching = False
        self.build()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.host.id:
            await send_result(interaction, f"Only <@{self.host.id}> can set up this giveaway.", ok=False)
            return False
        return True

    def build(self) -> None:
        self.clear_items()
        p = self.p
        is_ss = p.giveaway_type == logic.SPLIT_OR_STEAL
        c = discord.ui.Container(accent_color=discord.Color(ACCENT_LIVE))
        if self.image:
            c.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{self.image}")))
        c.add_item(discord.ui.TextDisplay(
            f"### {anim('gift')} Set up your giveaway\n**Not posted yet.** Add optional requirements, then press Launch."))
        if self._launching:
            c.add_item(working_line("Scheduling your giveaway..." if self.starts_at else "Posting your giveaway..."))
        start = (f"<t:{ts(self.starts_at)}:f> (<t:{ts(self.starts_at)}:R>), posted then" if self.starts_at
                 else "When you press Launch")
        info = [
            f"Prize: **{clean(p.prize)}**",
            "Split or Steal (2 finalists)" if is_ss else f"{p.winner_count} winner{'s' if p.winner_count != 1 else ''}",
            f"{text_icon('calendar')} Starts: {start}",
            f"{text_icon('clock')} Runs for {logic.format_duration(timedelta(seconds=p.duration_s))}",
            f"Channel: {self.channel.mention}",
            f"{text_icon('bell')} Ping: {self.ping_role.mention if self.ping_role else 'nobody'}",
        ]
        if is_ss:
            info.append(f"Decision window: {logic.format_duration(timedelta(seconds=p.decision_s))}")
        c.add_item(discord.ui.TextDisplay(tree(info)))
        req = []
        if self.required_role:
            req.append(f"{text_icon('key')} Needs {self.required_role.mention}")
        if self.blocked_role:
            req.append(f"{text_icon('ban')} {self.blocked_role.mention} can't enter")
        if p.min_points:
            req.append(f"{text_icon('chart')} {p.min_points} activity points")
        if p.min_account_age:
            req.append(f"{text_icon('clock')} Account {p.min_account_age}+ days old")
        if p.min_server_age:
            req.append(f"{text_icon('calendar')} In this server {p.min_server_age}+ days")
        if p.max_participants:
            req.append(f"{text_icon('users')} Member limit: {p.max_participants}")
        if p.ticket_multipliers:
            req.append(f"{text_icon('star')} Bonus entries: " + ", ".join(f"<@&{r}> {m}x" for r, m in p.ticket_multipliers.items()))
        c.add_item(discord.ui.TextDisplay("**Requirements**\n" + (tree(req) if req else tree(["Anyone can enter"]))))
        if p.custom_rules:
            c.add_item(discord.ui.TextDisplay("**Rules**\n" + "\n".join(f"{i}. {clean(r, logic.RULE_LEN_MAX)}" for i, r in enumerate(p.custom_rules, 1))))
        c.add_item(discord.ui.Separator(visible=True))

        sec = discord.ButtonStyle.secondary
        c.add_item(nav_row(
            self._b("Requirements", sec, self._reqs, "rules"),
            self._b("Required role", sec, lambda i: self._roles(i, "required"), "key"),
            self._b("Blocked role", sec, lambda i: self._roles(i, "blocked"), "ban"),
            self._b("Ping role", sec, lambda i: self._roles(i, "ping"), "bell"),
        ))
        c.add_item(nav_row(
            self._b("Bonus entries", sec, self._mults, "star"),
            self._b("Member limit", sec, self._cap, "users"),
            self._b("Start time", sec, self._start, "calendar"),
            self._b("Format: Split or Steal" if is_ss else "Format: Standard", sec, self._toggle_format, "split" if is_ss else "gift"),
            self._b("Decision window", sec, self._decision, "clock") if is_ss else None,
        ))
        c.add_item(nav_row(
            self._b("Schedule" if self.starts_at else "Launch", discord.ButtonStyle.success, self._launch, "play",
                    disabled=self._launching),
            self._b("Cancel", sec, self._cancel, "close", disabled=self._launching),
        ))
        self.add_item(c)

    def _b(self, label: str, style: discord.ButtonStyle, cb, icon_name: str, disabled: bool = False) -> discord.ui.Button:
        return icon_button(label, icon_name, style, cb, disabled=disabled)

    async def _show(self, interaction: discord.Interaction, result: Optional[str] = None) -> None:
        self.build()
        if interaction.response.is_done():
            await interaction.edit_original_response(view=self)
        else:
            await interaction.response.edit_message(view=self)
        if result:
            await send_result(interaction, result)

    async def _back(self, interaction: discord.Interaction) -> None:
        await self._show(interaction)

    async def _reqs(self, interaction: discord.Interaction) -> None:
        p = self.p

        async def done(i: discord.Interaction, values: Dict[str, str]) -> None:
            parsed = parse_requirements(values)
            if parsed is None:
                return await send_result(i, "Use whole numbers for points and days.", ok=False)
            old = (p.min_points, p.min_account_age, p.min_server_age, list(p.custom_rules))
            p.min_points, p.min_account_age, p.min_server_age, p.custom_rules = parsed
            errors = logic.validate_params(p)
            if errors:
                p.min_points, p.min_account_age, p.min_server_age, p.custom_rules = old
                return await send_result(i, "Check these:\n" + tree(errors), ok=False)
            await self._show(i, "Requirements saved.")

        await interaction.response.send_modal(FieldsModal("Requirements", requirements_fields(
            p.min_points, p.min_account_age, p.min_server_age, p.custom_rules), done))

    async def _cap(self, interaction: discord.Interaction) -> None:
        async def done(i: discord.Interaction, values: Dict[str, str]) -> None:
            val = _int_or(values["cap"], 0)
            if val is None:
                return await send_result(i, "Use a whole number, or leave it empty for no limit.", ok=False)
            old = self.p.max_participants
            self.p.max_participants = val or None
            errors = logic.validate_params(self.p)
            if errors:
                self.p.max_participants = old
                return await send_result(i, "Check these:\n" + tree(errors), ok=False)
            await self._show(i, f"Member limit set to {val}." if val else "Member limit removed.")

        await interaction.response.send_modal(FieldsModal("Member limit", [
            ("cap", "Most members who can enter", str(self.p.max_participants or "") or None, False, 7, False,
             "Empty for no limit. It ends when full.")], done))

    async def _start(self, interaction: discord.Interaction) -> None:
        async def done(i: discord.Interaction, values: Dict[str, str]) -> None:
            ok, when = logic.parse_start(values["start"], await self.cog.user_tz(i.user.id))
            problem = None if ok else "Write the start like `now`, `in 3h` or `sat 20:00`."
            problem = problem or logic.start_problem(when)
            if problem:
                return await send_result(i, problem, ok=False)
            self.starts_at = when
            await self._show(i, f"Starts <t:{ts(when)}:f>. Nothing is posted before then." if when else "Starts when you press Launch.")

        await interaction.response.send_modal(FieldsModal("Start time", [
            ("start", "Starts (now, in 3h, sat 20:00)", "now" if not self.starts_at else None, False, 40, False, "in 2h")], done))

    async def _decision(self, interaction: discord.Interaction) -> None:
        async def done(i: discord.Interaction, values: Dict[str, str]) -> None:
            delta = logic.parse_duration(values["window"])
            secs = int(delta.total_seconds()) if delta else 0
            if not (logic.DECISION_MIN_S <= secs <= logic.DECISION_MAX_S):
                return await send_result(i, "Pick between 1 minute and 7 days, like `12h` or `2d`.", ok=False)
            self.p.decision_s = secs
            await self._show(i, f"Finalists get {logic.format_duration(timedelta(seconds=secs))} to choose.")

        await interaction.response.send_modal(FieldsModal("Decision window", [
            ("window", "Time finalists get to choose (12h, 2d)", logic.format_duration(timedelta(seconds=self.p.decision_s)),
             False, 20, True, None)], done))

    async def _roles(self, interaction: discord.Interaction, mode: str) -> None:
        names = {"required": ("Required role", "**Only members with this role can enter.** Pick a role below.", "key"),
                 "blocked": ("Blocked role", "**Members with this role can't enter.** Pick a role below.", "ban"),
                 "ping": ("Ping role", "**This role is pinged when the giveaway starts.** Pick a role below.", "bell")}
        attr = {"required": "required_role", "blocked": "blocked_role", "ping": "ping_role"}[mode]

        async def pick(i: discord.Interaction, role: discord.Role) -> None:
            if mode == "ping":
                from utils.mentions import can_mention_role

                if not can_mention_role(i.user, role, self.channel):
                    return await send_result(i, f"You can't ping {role.mention} yourself, so Dexel won't ping it for you. "
                                                "Pick a role anyone can mention.", ok=False)
            else:
                problem = normal_role_problem(role)
                if problem:
                    return await send_result(i, problem, ok=False)
            setattr(self, attr, role)
            await self._show(i, f"{names[mode][0]} set to {role.name}.")

        async def clear(i: discord.Interaction) -> None:
            setattr(self, attr, None)
            await self._show(i, f"{names[mode][0]} cleared.")

        await interaction.response.edit_message(view=RolePickView(
            self, names[mode][0], names[mode][1], pick, self._back, clear if getattr(self, attr) else None, emoji=names[mode][2]))

    async def _mults(self, interaction: discord.Interaction) -> None:
        p = self.p

        async def pick(i: discord.Interaction, role: discord.Role) -> None:
            problem = normal_role_problem(role)
            if problem:
                return await send_result(i, problem, ok=False)

            async def done(i2: discord.Interaction, values: Dict[str, str]) -> None:
                v = _int_or(values["value"], 0) or 0
                old = dict(p.ticket_multipliers)
                if v <= 1:
                    p.ticket_multipliers.pop(str(role.id), None)
                else:
                    p.ticket_multipliers[str(role.id)] = v
                errors = logic.validate_params(p)
                if errors:
                    p.ticket_multipliers = old
                    return await send_result(i2, "Check these:\n" + tree(errors), ok=False)
                await self._show(i2, f"{role.name} now gets {v}x entries." if v > 1 else f"{role.name} has no bonus now.")

            await i.response.send_modal(FieldsModal("Bonus entries", [
                ("value", f"Entries for {role.name}"[:45], str(p.ticket_multipliers.get(str(role.id), 2)), False, 2, True,
                 f"{logic.MULTIPLIER_MIN}-{logic.MULTIPLIER_MAX}, or 1 to remove")], done))

        async def clear(i: discord.Interaction) -> None:
            p.ticket_multipliers = {}
            await self._show(i, "Bonus entries cleared.")

        current = ", ".join(f"<@&{r}> {m}x" for r, m in p.ticket_multipliers.items()) or "None yet"
        await interaction.response.edit_message(view=RolePickView(
            self, "Bonus entries",
            f"**Members with these roles get extra entries** ({logic.MULTIPLIER_MIN}x to {logic.MULTIPLIER_MAX}x). "
            f"If someone has several, the highest counts.\n{tree([f'Now: {current}'])}",
            pick, self._back, clear if p.ticket_multipliers else None, emoji="star"))

    async def _toggle_format(self, interaction: discord.Interaction) -> None:
        if self.p.giveaway_type == logic.STANDARD:
            self.p.giveaway_type, self.p.winner_count = logic.SPLIT_OR_STEAL, 2
        else:
            self.p.giveaway_type, self.p.winner_count = logic.STANDARD, 1
        await self._show(interaction, "Format set to Split or Steal." if self.p.giveaway_type == logic.SPLIT_OR_STEAL
                         else "Format set to Standard.")

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(view=card("Setup cancelled", "Nothing was posted.", emoji="close"))

    async def _launch(self, interaction: discord.Interaction) -> None:
        if self._launching:
            return await interaction.response.defer()
        if self.starts_at and logic.start_problem(self.starts_at):
            return await send_result(interaction, logic.start_problem(self.starts_at) or "", ok=False)
        self._launching = True
        await self._show(interaction)
        ok, msg, gid, jump = await self.cog.launch_giveaway(
            guild=interaction.guild,
            channel=self.channel,
            host=interaction.user,
            params=self.p,
            required_role_id=self.required_role.id if self.required_role else None,
            blocked_role_id=self.blocked_role.id if self.blocked_role else None,
            ping_role=self.ping_role,
            starts_at=self.starts_at,
        )
        if not ok:
            self._launching = False
            await self._show(interaction)
            return await send_result(interaction, msg, ok=False)
        self.stop()
        if self.starts_at:
            done = card("Giveaway scheduled",
                        f"Your giveaway for **{clean(self.p.prize)}** starts <t:{ts(self.starts_at)}:R> in {self.channel.mention}.\n"
                        + tree([f"Giveaway ID: {gid}", "Nothing is posted before it starts.",
                                "Change or cancel it in `/giveaway setup` > Giveaways."]),
                        emoji="calendar")
        else:
            done = card("Giveaway launched",
                        f"Your giveaway for **{clean(self.p.prize)}** is live in {self.channel.mention}.\n"
                        + tree([f"Giveaway ID: {gid}", f"[Jump to giveaway]({jump})"]), emoji="gift")
        await interaction.edit_original_response(view=done, attachments=[])


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
