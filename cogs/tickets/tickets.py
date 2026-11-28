"""Tickets (utils/theme.py TICKETS).

Members open a ticket from the panel post (a topic select when the server set topics, else one button), say what
they need in a modal, and get a private thread ``ticket-<number>``. Each ticket has **one card** that is edited in
place through every state: waiting, AI helping, staff called, being served, closed. Staff press Claim to take a
ticket (the AI pauses); closing posts the AI summary and a ``transcript-<number>.txt`` on the same card, in the log
channel and in the member's DM.

Services on the cog (``open_ticket``, ``claim_ticket``, ``release_ticket``, ``call_staff``, ``close_ticket``,
``delete_ticket``, ``refresh_card``, ``refresh_panel``) are shared by the buttons, ``/ticket close`` and the AI's
ticket tools (utils/agent/tools/ticket_tools.py). Each returns ``(ok, text)``.
"""

import asyncio
import io
import json
import logging
import re
import time
from collections import OrderedDict, defaultdict, deque
from datetime import datetime, timezone
from typing import List, Optional, Tuple, Union, Any, Dict

import discord
from discord import app_commands
from discord.ext import commands, tasks
from google.genai import types

from utils import theme as T
from utils.agent import AgentRunner, ToolContext
from utils.command_gate import CommandGate
from utils.decorators import require_bot_in_guild
from utils.permissions import check as perm_check, require_perm
from utils.rate_limiter import command_cooldown
from utils.llm import LLMHelper, build_server_info_prompt, cosine_similarity
from utils.ui import ModernV2LayoutView
from utils.members import ensure_chunked, resolve_member


MODULE = "tickets"
THEME = T.TICKETS
NO_PINGS = discord.AllowedMentions.none()


def icon(name: str) -> Any:
    return T.icon(THEME, name)


def text_icon(name: str) -> Any:
    return T.text_icon(THEME, name)


def emo(word: str, animated: bool = False) -> Any:
    return T.emoji(THEME, word, animated)


async def send_result(interaction: discord.Interaction, text: str, ok: bool = True) -> None:
    await T.send_result(interaction, text, ok, THEME)


def is_ticket_staff(member: Any, cfg: Optional[Dict[str, Any]]) -> bool:
    """True if the member holds the configured ticket staff role."""
    staff_role_id = (cfg or {}).get("staff_role_id")
    return bool(staff_role_id) and any(r.id == staff_role_id for r in getattr(member, "roles", []))


def is_staff_or_perm(member: Any, cfg: Optional[Dict[str, Any]], key: str) -> bool:
    """Ticket staff role, or the permissions.json rule for this component (Manage Channels)."""
    return is_ticket_staff(member, cfg) or perm_check(member, MODULE, "components", key)[0]


def ticket_owner_id(member: Any, ticket: Dict[str, Any], cfg: Optional[Dict[str, Any]]) -> Optional[int]:
    """Record owner for the 'ticket close' rule: staff own every ticket, everyone else only their own."""
    return getattr(member, "id", None) if is_ticket_staff(member, cfg) else ticket["user_id"]


def can_close_ticket(member: Any, ticket: Dict[str, Any], cfg: Optional[Dict[str, Any]], kind: str = "commands", key: str = "ticket close") -> bool:
    """Ticket creator, ticket staff role, or the permissions.json rule (Manage Channels)."""
    return perm_check(member, MODULE, kind, key, record_owner_id=ticket_owner_id(member, ticket, cfg))[0]


logger = logging.getLogger("dexel.tickets")


# ------------------------------------------------------------------------------------------ numbers and state

def ticket_label(ticket: Dict[str, Any]) -> str:
    """'042' (at least three digits, more when it grows), or the old random code for tickets from before numbers."""
    number = ticket.get("number")
    if number is not None:
        return f"{int(number):03d}"
    return str(ticket.get("_channel_name") or "").replace("closed-", "").replace("ticket-", "") or "?"


def thread_name(number: int) -> str:
    return f"ticket-{int(number):03d}"


def ticket_state(ticket: Dict[str, Any]) -> str:
    """waiting / ai / called / serving / closed: what the card shows."""
    if ticket.get("status") == "closed":
        return "closed"
    if ticket.get("claimed_by"):           # staff pressed Claim, or replied first (that claims it too)
        return "serving"
    if ticket.get("staff_called_at"):
        return "called"
    if ticket.get("ai_active"):
        return "ai"
    return "waiting"


def _ts(value: Any) -> Optional[int]:
    return int(value.timestamp()) if hasattr(value, "timestamp") else None


def status_line(ticket: Dict[str, Any], state: Optional[str] = None) -> str:
    """The sentence under the card heading. Plain words, no clock times (Discord shows relative ones)."""
    state = state or ticket_state(ticket)
    if state == "closed":
        who = f"<@{ticket['closed_by_id']}>" if ticket.get("closed_by_id") else "Dexel"
        when = _ts(ticket.get("closed_at"))
        return f"Closed by {who}" + (f" <t:{when}:R>." if when else ".")
    if state == "serving":
        return f"<@{ticket['claimed_by']}> is helping you." if ticket.get("claimed_by") else "Staff are helping you."
    if state == "called":
        when = _ts(ticket.get("staff_called_at"))
        return "Staff were called" + (f" <t:{when}:R>" if when else "") + ". The AI is paused."
    if state == "ai":
        return "The AI is helping. Press Call staff any time to get a person."
    return "Staff were told. Someone will reply here."


LAMP = {"waiting": "lamp", "ai": "ai", "called": "bell", "serving": "claim", "closed": "closed"}


# ------------------------------------------------------------------------------------------ live line

def live_line(stats: Dict[str, Any]) -> str:
    """'3 open · 1 waiting · longest wait started 12 minutes ago' for the panel post."""
    open_n = int(stats.get("open") or 0)
    if not open_n:
        return "No open tickets. Staff usually answer quickly."
    bits = [f"{open_n} open"]
    waiting = int(stats.get("waiting") or 0)
    if waiting:
        bits.append(f"{waiting} waiting")
        oldest = _ts(stats.get("oldest_wait"))
        if oldest:
            bits.append(f"longest wait started <t:{oldest}:R>")
    return " · ".join(bits)


def can_ping_role(guild: discord.Guild, channel: Any, role: Optional[discord.Role]) -> bool:
    """Whether Dexel's role ping will notify: the role is mentionable, or Dexel may mention every role here."""
    if role is None:
        return False
    if role.mentionable:
        return True
    me = getattr(guild, "me", None)
    if me is None:
        return False
    perms = channel.permissions_for(me) if channel is not None else me.guild_permissions
    return bool(perms.mention_everyone)
VALID_MSG_TYPES = {discord.MessageType.default, discord.MessageType.reply}
ROUGH_TOKEN_LIMIT = 50_000


def parse_duration(value: str) -> Optional[int]:
    """Convert duration string like 30s, 5m, 1h, 1d, 7d to seconds, or '0'/'disable' to 0. Returns None if invalid."""
    val = value.strip().lower()
    if val in ("0", "off", "none", "disable", "disabled", "false"):
        return 0
    match = re.fullmatch(r"(\d+)\s*(s(?:ec(?:ond)?s?)?|m(?:in(?:ute)?s?)?|h(?:(?:ou)?rs?)?|d(?:ays?)?|w(?:eeks?)?)", val)
    if not match:
        return None
    amount = int(match.group(1))
    unit_raw = match.group(2)
    if unit_raw.startswith("s"):
        unit = "s"
    elif unit_raw.startswith("m"):
        unit = "m"
    elif unit_raw.startswith("h"):
        unit = "h"
    elif unit_raw.startswith("d"):
        unit = "d"
    elif unit_raw.startswith("w"):
        unit = "w"
    else:
        return None
    multiplier = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
    return amount * multiplier


def format_duration_display(seconds: Optional[int]) -> str:
    """Format seconds into a compact human-readable string (e.g. 'Disabled', '15m', '2h', '1d', '3d 12h')."""
    if seconds is None or seconds <= 0:
        return "Disabled"
    days = seconds // 86400
    rem = seconds % 86400
    hours = rem // 3600
    rem = rem % 3600
    mins = rem // 60
    secs = rem % 60
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if mins > 0 and (days == 0 or hours == 0):
        parts.append(f"{mins}m")
    if not parts:
        parts.append(f"{secs}s" if secs > 0 else "0s")
    return " ".join(parts)


def format_duration_human(seconds: int) -> str:
    """Format duration in natural text like '1 day', '3 days', '2 hours', '15 minutes'."""
    if seconds >= 86400:
        days = round(seconds / 86400, 1)
        if days.is_integer():
            days = int(days)
        return f"{days} day{'s' if days != 1 else ''}"
    elif seconds >= 3600:
        hours = round(seconds / 3600, 1)
        if hours.is_integer():
            hours = int(hours)
        return f"{hours} hour{'s' if hours != 1 else ''}"
    elif seconds >= 60:
        mins = max(1, int(seconds // 60))
        return f"{mins} minute{'s' if mins != 1 else ''}"
    return f"{seconds} second{'s' if seconds != 1 else ''}"


def relative_time(created_at: datetime) -> str:
    """Return a human-readable relative timestamp like '2h 5m ago'."""
    now = datetime.now(timezone.utc)
    age = now - created_at
    total_secs = int(age.total_seconds())

    if total_secs < 60:
        return f"{total_secs}s ago"
    elif total_secs < 3600:
        return f"{total_secs // 60}m ago"
    elif total_secs < 86400:
        h, m = total_secs // 3600, (total_secs % 3600) // 60
        return f"{h}h {m}m ago"
    else:
        d, h = total_secs // 86400, (total_secs % 86400) // 3600
        return f"{d}d {h}h ago"


def format_messages(messages: List[discord.Message]) -> str:
    """Format messages from oldest to newest into structured transcript lines, preserving user inquiries, bot/AI answers, and opening modal reason embeds."""
    lines: List[str] = []
    for msg in messages:
        if msg.type not in VALID_MSG_TYPES:
            continue

        content_parts: List[str] = []
        if msg.content and msg.content.strip():
            content_parts.append(msg.content.strip())

        # Extract text from embeds (especially welcome embed with initial Reason for Ticket)
        for emb in msg.embeds:
            emb_snippets: List[str] = []
            if emb.title and "Ticket Summary" not in emb.title:
                emb_snippets.append(f"[{emb.title}]")
            if emb.description:
                emb_snippets.append(emb.description)
            for field in emb.fields:
                emb_snippets.append(f"{field.name}: {field.value}")
            if emb_snippets:
                content_parts.append(" | ".join(emb_snippets))

        if msg.attachments:
            names = ", ".join(a.filename for a in msg.attachments)
            content_parts.append(f"[attachment: {names}]")

        content = " ".join(content_parts).strip()
        if not content:
            continue

        if msg.reference and msg.type == discord.MessageType.reply:
            content = f"[replying to msg id {msg.reference.message_id}] " + content

        author_label = msg.author.display_name
        if msg.author.bot:
            author_label += " (Bot/AI)"

        time_str = relative_time(msg.created_at)
        lines.append(f"[{time_str}] {author_label} ({msg.author.id}): {content}")

    return "\n".join(lines)


def split_discord_message(text: str, max_chars: int = 1900) -> List[str]:
    """Splits long AI markdown text into safe chunks (<2000 chars) while preserving code fence integrity."""
    if not text or len(text) <= max_chars:
        return [text] if text else []

    chunks: List[str] = []
    lines = text.split("\n")
    current_chunk: List[str] = []
    current_length = 0
    in_code_block = False
    code_lang = ""

    for line in lines:
        stripped = line.strip()
        is_fence = stripped.startswith("```")

        projected_len = current_length + len(line) + 1 + (4 if in_code_block else 0)
        if projected_len > max_chars and current_chunk:
            if in_code_block:
                current_chunk.append("```")
            chunks.append("\n".join(current_chunk))

            current_chunk = []
            if in_code_block:
                current_chunk.append(f"```{code_lang}")
                current_length = len(current_chunk[0]) + 1
            else:
                current_length = 0

        current_chunk.append(line)
        current_length += len(line) + 1

        if is_fence:
            if in_code_block:
                in_code_block = False
                code_lang = ""
            else:
                in_code_block = True
                code_lang = stripped[3:].strip()

    if current_chunk:
        chunks.append("\n".join(current_chunk))

    return chunks


def build_ticket_system_prompt(
    guild: Optional[discord.Guild],
    user: Optional[Union[discord.User, discord.Member]],
    server_info: str = "",
    custom_prompt: str = "",
) -> str:
    """Builds the comprehensive system instruction for the ReAct Ticket Support Agent."""
    base = (
        "You are Dexel's autonomous AI Support Agent, assisting a user directly within a private Discord support ticket.\n"
        "Your goal is to provide accurate, helpful, polite, and concise support to resolve the user's inquiry.\n\n"
        "Key Operating Guidelines:\n"
        "1. Be concise, direct, and helpful. Format your responses with clean Markdown.\n"
        "2. You have access to tools. Ticket actions go through `run_module_action` with module `tickets`: action `search_faq` (args {\"query\": ...}) to check server documentation/FAQs, action `info` to inspect this ticket.\n"
        "3. **Staff Escalation**: If the user explicitly asks to speak to human staff/admins, or if you cannot solve their inquiry, run the `tickets` action `call_staff` with a 2-3 sentence `reason` summarising the issue, what was tried, and what staff should help with. It is staged for the user to confirm; once run it notifies staff and pauses AI responses.\n"
        "4. **Closing Tickets**: If the user explicitly asks to close, delete, or resolve the ticket (e.g. 'close ticket', 'issue resolved, close it'), run the `tickets` action `close` (optional `reason`). It is staged for the user to confirm.\n"
        "5. Always maintain a professional and courteous tone."
    )
    parts = [base]
    if server_info:
        parts.append(f"\n[SERVER CONTEXT]\n{server_info}")
    if custom_prompt:
        parts.append(f"\n[SERVER CUSTOM SUPPORT GUIDELINES]\n{custom_prompt}")
    if guild:
        parts.append(f"\nCurrent Server: {guild.name} (ID: {guild.id})")
        try:
            from utils.censor import get_cached_censor_mode
            c_mode = get_cached_censor_mode(guild.id)
            if c_mode == "clean":
                parts.append("[CENSOR POLICY: Replace all profanity, vulgarity, swear words (e.g. fuck, bitch, shit, ass), slurs, and hate speech with [censored].]")
            elif c_mode == "censored":
                parts.append("[CENSOR POLICY: Mask all profanity, vulgarity, swear words (e.g. f***, b****, s***, a**), slurs, and hate speech with asterisks preserving the first letter.]")
        except Exception:
            pass
    if user:
        parts.append(f"Ticket User: {user.display_name} (ID: {user.id})")
    return "\n".join(parts)


def reconstruct_ticket_history(messages: List[discord.Message], bot_id: int) -> List[types.Content]:
    """Reconstructs types.Content turns from Discord channel messages for multi-turn ReAct reasoning."""
    raw_turns: List[Tuple[str, str]] = []
    for msg in messages:
        if not msg.content or msg.content.startswith("/"):
            continue
        if msg.author.id == bot_id:
            role = "model"
        else:
            role = "user"
        raw_turns.append((role, msg.clean_content or msg.content))

    contents: List[types.Content] = []
    for role, text in raw_turns:
        if not contents and role != "user":
            continue
        if contents and contents[-1].role == role:
            prev_parts = list(contents[-1].parts or [])
            prev_parts.append(types.Part.from_text(text="\n" + text))
            contents[-1] = types.Content(role=role, parts=prev_parts)
        else:
            contents.append(types.Content(role=role, parts=[types.Part.from_text(text=text)]))

    return contents


# ------------------------------------------------------------------------------------------ cards

def notice_view(text: str, word: str = "ticket", accent: Optional[int] = None, animated: bool = False) -> ModernV2LayoutView:
    """A small themed card for notes in a ticket (AI paused, inactivity, closing soon). Never plain text."""
    view = ModernV2LayoutView(timeout=None)
    view.add_item(discord.ui.Container(
        discord.ui.TextDisplay(f"{emo(word, animated)} {text}"[:3900]),
        accent_color=accent if accent is not None else THEME.accent,
    ))
    return view


def staff_call_view(member: Any, role: Optional[discord.Role], summary: str = "") -> ModernV2LayoutView:
    """The staff call: the role mention sits inside the card (V2 messages have no content)."""
    view = ModernV2LayoutView(timeout=None)
    who = role.mention if role else "Staff"
    lines = [f"## {emo('bell', True)} Staff called",
             f"{who}, {getattr(member, 'mention', 'the member')} wants a person. The AI is paused."]
    items: List[discord.ui.Item] = [discord.ui.TextDisplay("\n".join(lines))]
    summary = (summary or "").strip()
    if summary:
        items.append(discord.ui.Separator(visible=True))
        items.append(discord.ui.TextDisplay(f"**What the AI found**\n{T.tree([summary[:900]], THEME)}"))
    items.append(discord.ui.TextDisplay("-# Press Claim on the ticket card to take it."))
    view.add_item(discord.ui.Container(*items, accent_color=T.TICKET_ACCENT["called"]))
    return view


def _button(label: str, name: str, style: discord.ButtonStyle, custom_id: str, disabled: bool = False) -> discord.ui.Button:
    return discord.ui.Button(label=label, emoji=icon(name), style=style, custom_id=custom_id, disabled=disabled)


CLOSE_ID = "ticket_control_close_btn"
CALL_ID = "ticket_control_call_staff_btn"
CLAIM_ID = "ticket_claim_btn"
RELEASE_ID = "ticket_release_btn"
DELETE_ID = "closed_ticket_delete_btn"
PANEL_BUTTON_ID = "ticket_panel_create_btn"
PANEL_SELECT_ID = "ticket_panel_topic_select"


def _ai_failed_text(e: BaseException) -> str:
    """A short friendly line for a failed ticket AI turn (raw detail stays in the error log)."""
    from utils.ai_error_ui import pick_line
    from utils.ai_errors import classify

    return f"{pick_line(classify(e))} Staff will help you instead."


class TicketCardView(ModernV2LayoutView):
    """The one card a ticket has. Built from the ticket row; the same class (with no ticket) is registered as a
    persistent view so its buttons keep working after a restart."""

    def __init__(self, bot: commands.Bot, ticket: Optional[Dict[str, Any]] = None, cfg: Optional[Dict[str, Any]] = None,
                 *, picture: Optional[str] = None, working: Optional[str] = None, summary: Optional[str] = None,
                 transcript: Optional[str] = None, for_log: bool = False) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        if ticket is None:
            # Persistent registration: every button the card can show, so any posted card routes here.
            row = discord.ui.ActionRow()
            for b in (_button("Close", "lock", discord.ButtonStyle.danger, CLOSE_ID),
                      _button("Call staff", "bell", discord.ButtonStyle.secondary, CALL_ID),
                      _button("Claim", "hand", discord.ButtonStyle.primary, CLAIM_ID),
                      _button("Release", "undo", discord.ButtonStyle.secondary, RELEASE_ID),
                      _button("Delete", "trash", discord.ButtonStyle.danger, DELETE_ID)):
                b.callback = self._route(b.custom_id)
                row.add_item(b)
            self.add_item(row)
            return
        self._build(ticket, cfg or {}, picture, working, summary, transcript, for_log)

    def _build(self, t: Dict[str, Any], cfg: Dict[str, Any], picture: Optional[str], working: Optional[str],
               summary: Optional[str], transcript: Optional[str], for_log: bool) -> None:
        state = ticket_state(t)
        items: List[discord.ui.Item] = []
        if picture:
            items.append(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{picture}")))
        heading = f"## {emo('ticket', state in ('waiting', 'called'))} Ticket {ticket_label(t)}"
        status = f"{emo(LAMP[state], state in ('waiting', 'called'))} {status_line(t, state)}"
        items.append(discord.ui.TextDisplay(f"{heading}\n{status}"))
        meta = [f"Opened by <@{t['user_id']}>"]
        if t.get("topic"):
            meta.append(str(t["topic"])[:100])
        opened = _ts(t.get("created_at"))
        if opened:
            meta.append(f"<t:{opened}:R>")
        items.append(discord.ui.TextDisplay("-# " + " · ".join(meta)))
        welcome = (cfg.get("embed_description") or "").strip()
        if welcome and state != "closed" and not for_log:
            items.append(discord.ui.TextDisplay(welcome[:600]))
        reason = (t.get("reason") or "").strip()
        if reason:
            items.append(discord.ui.Separator(visible=True))
            quoted = "\n".join(f"> {line}" for line in reason[:1000].splitlines() if line.strip())
            items.append(discord.ui.TextDisplay(f"**What it's about**\n{quoted}"))
        if summary:
            items.append(discord.ui.Separator(visible=True))
            items.append(discord.ui.TextDisplay(summary[:1800]))
        if transcript:
            items.append(discord.ui.File(f"attachment://{transcript}"))
        if working:
            items.append(discord.ui.TextDisplay(f"{T.loading(THEME)} {working}"))
        buttons = [] if for_log else self._buttons(state, bool(working))
        if buttons:
            items.append(discord.ui.Separator(visible=True))
            row = discord.ui.ActionRow()
            for b in buttons:
                b.callback = self._route(b.custom_id)
                row.add_item(b)
            items.append(row)
        self.add_item(discord.ui.Container(*items, accent_color=T.TICKET_ACCENT[state]))

    @staticmethod
    def _buttons(state: str, locked: bool) -> List[discord.ui.Button]:
        if state == "closed":
            return [_button("Delete", "trash", discord.ButtonStyle.danger, DELETE_ID, locked)]
        out = [_button("Close", "lock", discord.ButtonStyle.danger, CLOSE_ID, locked)]
        if state in ("waiting", "ai"):
            out.append(_button("Call staff", "bell", discord.ButtonStyle.secondary, CALL_ID, locked))
        if state == "serving":
            out.append(_button("Release", "undo", discord.ButtonStyle.secondary, RELEASE_ID, locked))
        else:
            out.append(_button("Claim", "hand", discord.ButtonStyle.primary, CLAIM_ID, locked))
        return out

    def _route(self, custom_id: str):
        async def handler(interaction: discord.Interaction) -> None:
            cog: Any = self.bot.get_cog("ticket")
            if cog is None or not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
                await send_result(interaction, "Tickets aren't loaded right now. Try again in a moment.", ok=False)
                return
            await cog.on_card_button(interaction, custom_id)
        return handler


class TicketReasonModal(discord.ui.Modal, title="Open a ticket"):
    reason = discord.ui.TextInput(
        label="What do you need help with?",
        style=discord.TextStyle.paragraph,
        placeholder="Say what happened and what you already tried.",
        max_length=1000,
        required=True,
    )

    def __init__(self, bot: commands.Bot, topic: Optional[str] = None) -> None:
        super().__init__()
        self.bot = bot
        self.topic = topic
        if topic:
            self.title = f"Open a ticket: {topic}"[:45]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cog: Any = self.bot.get_cog("ticket")
        if cog is None:
            await send_result(interaction, "Tickets aren't loaded right now. Try again in a moment.", ok=False)
            return
        await cog.open_ticket(interaction, self.reason.value, self.topic)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in TicketReasonModal: {error}", exc_info=error)
        await send_result(interaction, "Something went wrong opening your ticket. Try again in a moment.", ok=False)


class TicketPanelView(ModernV2LayoutView):
    """The public panel post: picture, title and text, a live line, then a topic select or one Open button."""

    def __init__(self, bot: commands.Bot, cfg: Optional[Dict[str, Any]] = None, stats: Optional[Dict[str, Any]] = None,
                 picture: Optional[str] = None) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        if cfg is None:
            # Persistent registration: both controls a posted panel can have.
            button = discord.ui.Button(label="Open a ticket", style=discord.ButtonStyle.primary,
                                       custom_id=PANEL_BUTTON_ID, emoji=icon("ticket"))
            button.callback = self.open_button
            select = discord.ui.Select(custom_id=PANEL_SELECT_ID, options=[discord.SelectOption(label="Topic", value="0")])
            select.callback = self.pick_topic
            self.add_item(discord.ui.ActionRow(button))
            self.add_item(discord.ui.ActionRow(select))
            return
        from utils.modules.specs.tickets import DEFAULT_TEXT, DEFAULT_TITLE

        title = (cfg.get("embed_title") or DEFAULT_TITLE).strip()
        text = (cfg.get("embed_description") or DEFAULT_TEXT).strip()
        items: List[discord.ui.Item] = []
        if picture:
            items.append(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{picture}")))
        items.append(discord.ui.TextDisplay(f"## {emo('ticket', True)} {title[:200]}\n{text[:1800]}"))
        items.append(discord.ui.TextDisplay(f"-# {emo('lamp', True)} {live_line(stats or {})}"))
        items.append(discord.ui.Separator(visible=True))
        topics = list(cfg.get("topics") or [])[:10]
        if topics:
            select = discord.ui.Select(
                custom_id=PANEL_SELECT_ID,
                placeholder="Pick a topic to open a ticket",
                options=[discord.SelectOption(label=str(tp["heading"])[:100], value=str(i),
                                              description=(str(tp.get("subheading") or "")[:100] or None),
                                              emoji=text_icon("ticket"))
                         for i, tp in enumerate(topics)],
            )
            select.callback = self.pick_topic
            items.append(discord.ui.ActionRow(select))
        else:
            button = discord.ui.Button(label="Open a ticket", style=discord.ButtonStyle.primary,
                                       custom_id=PANEL_BUTTON_ID, emoji=icon("ticket"))
            button.callback = self.open_button
            items.append(discord.ui.ActionRow(button))
        self.add_item(discord.ui.Container(*items, accent_color=THEME.accent))

    async def open_button(self, interaction: discord.Interaction) -> None:
        await self._start(interaction, None)

    async def pick_topic(self, interaction: discord.Interaction) -> None:
        value = ((interaction.data or {}).get("values") or ["0"])[0]
        await self._start(interaction, value)

    async def _start(self, interaction: discord.Interaction, topic_index: Optional[str]) -> None:
        cog: Any = self.bot.get_cog("ticket")
        if cog is None or not interaction.guild:
            await send_result(interaction, "Tickets aren't loaded right now. Try again in a moment.", ok=False)
            return
        cfg, problem = await cog.check_can_open(interaction.guild, interaction.user)
        if problem:
            await send_result(interaction, problem, ok=False)
            return
        topic = None
        topics = list(cfg.get("topics") or [])
        if topic_index is not None and topics:
            try:
                topic = topics[int(topic_index)]["heading"]
            except (ValueError, IndexError, KeyError):
                await send_result(interaction, "That topic was just changed. Pick one again.", ok=False)
                return
        await interaction.response.send_modal(TicketReasonModal(self.bot, topic))


async def panel_picture(guild: discord.Guild) -> Optional[discord.File]:
    """The ticket panel picture. Dexel Base draws none, so the panel is text only."""
    return None


async def post_ticket_panel(bot: commands.Bot, channel: discord.TextChannel, cfg: Dict[str, Any]) -> discord.Message:
    """Post the ticket panel in ``channel`` and remember it (Send panel, 1-click setup)."""
    stats = await bot.db_manager.ticket_queue_stats(channel.guild.id)
    file = await panel_picture(channel.guild)
    view = TicketPanelView(bot, cfg, stats, file.filename if file else None)
    msg = await channel.send(view=view, allowed_mentions=NO_PINGS, **({"file": file} if file else {}))
    await bot.db_manager.update_module_config(MODULE, channel.guild.id, panel_channel_id=channel.id, panel_message_id=msg.id)
    return msg


async def update_posted_panel(bot: commands.Bot, guild: discord.Guild, cfg: Dict[str, Any], picture: bool = True) -> bool:
    """Edit the posted panel to the current title, text, topics and live line. ``picture=False`` (live line only)
    keeps the uploaded picture. False when there is no panel to edit."""
    channel = guild.get_channel(int(cfg["panel_channel_id"])) if cfg.get("panel_channel_id") else None
    if not isinstance(channel, discord.TextChannel) or not cfg.get("panel_message_id"):
        return False
    stats = await bot.db_manager.ticket_queue_stats(guild.id)
    message = channel.get_partial_message(int(cfg["panel_message_id"]))
    if not picture:
        try:
            await message.edit(view=TicketPanelView(bot, cfg, stats, None))
            return True
        except discord.NotFound:
            return False
        except discord.HTTPException:
            pass  # a panel from before pictures: post the picture once below
    file = await panel_picture(guild)
    view = TicketPanelView(bot, cfg, stats, file.filename if file else None)
    try:
        await message.edit(view=view, attachments=[file] if file else [])
        return True
    except discord.HTTPException:
        return False


STAFF_ADD_LIMIT = 50          # staff added to each private thread (in parallel); the role ping covers the rest
STAFF_CALL_COOLDOWN = 600.0
PANEL_REFRESH_DELAY = 5.0


@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.allowed_installs(guilds=True, users=True)
class Tickets(commands.GroupCog, name="ticket", description="Ticket system commands"):
    """Tickets: private support threads with an AI first reply, Claim, transcripts and a live panel."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.llm = LLMHelper()
        self.agent = AgentRunner()
        self.ticket_histories: Dict[int, deque[types.Content]] = defaultdict(lambda: deque(maxlen=20))
        self.inactivity_warned: set[int] = set()
        self._staff_call_at: Dict[int, float] = {}
        self._panel_tasks: Dict[int, asyncio.Task] = {}
        self.auto_close_loop.start()

    def cog_unload(self) -> None:
        self.auto_close_loop.cancel()
        for task in self._panel_tasks.values():
            task.cancel()

    async def get_or_build_history(self, channel: Union[discord.TextChannel, discord.Thread]) -> List[types.Content]:
        """Retrieves active conversation history or reconstructs turns from recent messages."""
        if channel.id in self.ticket_histories and len(self.ticket_histories[channel.id]) > 0:
            return list(self.ticket_histories[channel.id])

        recent_messages: List[discord.Message] = []
        async for m in channel.history(limit=15, oldest_first=True):
            if m.type in VALID_MSG_TYPES:
                recent_messages.append(m)

        history = reconstruct_ticket_history(recent_messages, self.bot.user.id if self.bot.user else 0)
        self.ticket_histories[channel.id] = deque(history, maxlen=20)
        return history
    # ------------------------------------------------------------------------------------------ FAQ services
    # Shared by the FAQ dashboard (AddFAQModal / RemoveFAQSelect).

    FAQ_QUESTION_MAX = 200
    FAQ_ANSWER_MAX = 1500

    async def add_faq(self, guild_id: int, question: str, answer: str, created_by: Optional[int] = None) -> Tuple[bool, str]:
        """Add a knowledge-base FAQ (max 25 per server), with its search embedding."""
        db = getattr(self.bot, "db_manager", None)
        if not db:
            return False, "Tickets can't reach the database right now. Try again in a moment."
        q_text = (question or "").strip()
        a_text = (answer or "").strip()
        if not q_text or not a_text:
            return False, "An FAQ needs both a question and an answer."
        if len(q_text) > self.FAQ_QUESTION_MAX:
            return False, f"The question must be at most {self.FAQ_QUESTION_MAX} characters."
        if len(a_text) > self.FAQ_ANSWER_MAX:
            return False, f"The answer must be at most {self.FAQ_ANSWER_MAX} characters."
        emb, emb_model = await self.llm.get_embedding_with_model(f"{q_text}\n{a_text}")
        return await db.add_ticket_faq(
            guild_id=guild_id,
            question=q_text,
            answer=a_text,
            embedding=emb,
            embedding_model=emb_model,
            created_by=created_by,
        )

    async def remove_faq(self, guild_id: int, faq_id: int) -> Tuple[bool, str]:
        """Delete one of this server's FAQs."""
        db = getattr(self.bot, "db_manager", None)
        if not db:
            return False, "Tickets can't reach the database right now. Try again in a moment."
        if not await db.delete_ticket_faq(guild_id, int(faq_id)):
            return False, "No FAQ with that ID in this server."
        return True, "FAQ deleted."


    # ------------------------------------------------------------------------------------------ ticket services
    # Shared by the panel, the card buttons, /ticket close and the AI's ticket tools.

    NOT_A_TICKET = "This channel isn't an open ticket."

    async def ticket_row(self, channel: Any) -> Optional[Dict[str, Any]]:
        db = getattr(self.bot, "db_manager", None)
        if not db or channel is None:
            return None
        row = await db.get_ticket_by_channel(channel.id)
        if not row:
            return None
        t = dict(row)
        t["_channel_name"] = getattr(channel, "name", "")
        return t

    async def get_open_ticket(self, channel: Any) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """(ticket, config) for an open ticket in this channel, or (None, None)."""
        guild = getattr(channel, "guild", None)
        if guild is None:
            return None, None
        ticket = await self.ticket_row(channel)
        if not ticket or ticket["status"] == "closed":
            return None, None
        cfg = await self.bot.db_manager.get_module_config(MODULE, guild.id)
        return ticket, cfg

    # --- opening ---

    async def check_can_open(self, guild: discord.Guild, member: Any) -> Tuple[Dict[str, Any], Optional[str]]:
        """(config, problem): whether ``member`` may open a ticket right now."""
        db = getattr(self.bot, "db_manager", None)
        if not db:
            return {}, "Tickets can't reach the database right now. Try again in a moment."
        cfg = await db.get_module_config(MODULE, guild.id)
        if not await CommandGate.is_module_enabled(self.bot, guild.id, MODULE) or not cfg.get("enabled"):
            return cfg, "Tickets are off in this server right now."
        if not (cfg.get("ticket_channel_id") or cfg.get("panel_channel_id")):
            return cfg, "Tickets aren't set up here yet. Ask a server admin to run /ticket setup."
        max_open = int(cfg.get("max_open") or 1)
        if await db.count_user_open_tickets(guild.id, member.id) >= max_open:
            existing = await db.get_user_open_ticket(guild.id, member.id)
            where = f" Yours is <#{existing['channel_id']}>." if existing else ""
            limit = "one open ticket" if max_open == 1 else f"{max_open} open tickets"
            return cfg, f"You can have {limit} at a time.{where} Close it first to open a new one."
        return cfg, None

    async def _ticket_parent(self, guild: discord.Guild, cfg: Dict[str, Any], fallback: Any) -> Optional[discord.TextChannel]:
        cid = cfg.get("ticket_channel_id") or cfg.get("panel_channel_id")
        ch = guild.get_channel(int(cid)) if cid else None
        if ch is None and cid:
            try:
                ch = await guild.fetch_channel(int(cid))
            except discord.HTTPException:
                ch = None
        if not isinstance(ch, discord.TextChannel) and isinstance(fallback, discord.TextChannel):
            ch = fallback
        return ch if isinstance(ch, discord.TextChannel) else None

    async def add_staff(self, thread: discord.Thread, role: Optional[discord.Role]) -> None:
        """Add staff members to a private thread in parallel, so Discord notifies them even when the role ping
        can't (role not mentionable). Never edits the role."""
        if role is None:
            return
        guild = thread.guild
        await ensure_chunked(guild)
        members = [m for m in role.members if not m.bot][:STAFF_ADD_LIMIT]  # cache-ok: list loaded just above

        async def add(m: discord.Member) -> None:
            try:
                await thread.add_user(m)
            except discord.HTTPException:
                pass

        await asyncio.gather(*(add(m) for m in members))

    async def open_ticket(self, interaction: discord.Interaction, reason: str, topic: Optional[str] = None) -> Tuple[bool, str]:
        """The modal's submit: number, private thread, the card, then the AI's first reply (or a staff ping).

        One open at a time per member and server, so two quick submits can't both pass the max-open check."""
        key = (interaction.guild_id or 0, interaction.user.id)
        locks = self.__dict__.setdefault("_open_locks", {})
        lock = locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                return await self._open_ticket(interaction, reason, topic)
        finally:
            if not lock.locked() and locks.get(key) is lock:
                locks.pop(key, None)

    async def _open_ticket(self, interaction: discord.Interaction, reason: str, topic: Optional[str] = None) -> Tuple[bool, str]:
        guild, member = interaction.guild, interaction.user
        if guild is None:
            await send_result(interaction, "Open tickets inside a server.", ok=False)
            return False, "not in a server"
        await interaction.response.defer(ephemeral=True, thinking=True)
        cfg, problem = await self.check_can_open(guild, member)
        if problem:
            await send_result(interaction, problem, ok=False)
            return False, problem
        parent = await self._ticket_parent(guild, cfg, interaction.channel)
        if parent is None:
            text = "The ticket channel is gone. Ask a server admin to pick one in /ticket setup."
            await send_result(interaction, text, ok=False)
            return False, text

        db = self.bot.db_manager
        number = await db.next_ticket_number(guild.id)
        try:
            thread = await parent.create_thread(
                name=thread_name(number), auto_archive_duration=10080, type=discord.ChannelType.private_thread,
                invitable=False, reason=f"Ticket {number:03d} opened by {member}",
            )
        except discord.Forbidden:
            text = (f"Dexel can't open private threads in {parent.mention}. Ask an admin to give it Create Private "
                    "Threads and Send Messages in Threads, or run 1-click setup.")
            await send_result(interaction, text, ok=False)
            return False, text
        except discord.HTTPException as e:
            logger.warning(f"Failed creating ticket thread: {e}")
            text = "Discord didn't let Dexel open the thread (the channel may have too many threads). Try again later."
            await send_result(interaction, text, ok=False)
            return False, text

        staff_role = guild.get_role(int(cfg["staff_role_id"])) if cfg.get("staff_role_id") else None
        ai_on = bool(cfg.get("ai_enabled"))
        add_member = thread.add_user(member)
        await asyncio.gather(add_member, self.add_staff(thread, staff_role), return_exceptions=True)
        row = await db.create_ticket(guild_id=guild.id, channel_id=thread.id, user_id=member.id, ai_active=ai_on,
                                     number=number, topic=topic, reason=reason.strip())
        ticket = dict(row)
        ticket["_channel_name"] = thread.name

        mentions = discord.AllowedMentions(users=[member], roles=[staff_role] if (staff_role and not ai_on) else False,
                                           everyone=False)
        view, files = await self.card(guild, ticket, cfg)
        if not ai_on and staff_role:
            view = self._with_ping(view, staff_role)
        card = await thread.send(view=view, files=files, allowed_mentions=mentions)
        await db.set_ticket_card(thread.id, card.id)
        await send_result(interaction, f"Ticket {ticket_label(ticket)} is open: {thread.mention}")
        self.schedule_panel_refresh(guild)
        if ai_on:
            await self._first_ai_reply(interaction, thread, cfg, reason, topic, staff_role)
        return True, f"Ticket {ticket_label(ticket)} opened in {thread.mention}."

    @staticmethod
    def _with_ping(view: ModernV2LayoutView, role: discord.Role) -> ModernV2LayoutView:
        """Put the staff role mention inside the card (V2 messages can't have content)."""
        for item in view.walk_children():
            if isinstance(item, discord.ui.TextDisplay) and item.content.startswith("-# Opened by"):
                item.content = f"{role.mention}\n{item.content}"
                break
        return view

    async def _first_ai_reply(self, interaction: discord.Interaction, thread: discord.Thread, cfg: Dict[str, Any],
                              reason: str, topic: Optional[str], staff_role: Optional[discord.Role]) -> None:
        guild, member = interaction.guild, interaction.user
        db = self.bot.db_manager
        try:
            usage = await db.get_guild_daily_token_usage(guild.id)
            if usage.get("remaining", 0) <= 0:
                await self._ai_unavailable(thread, staff_role, "The server's AI usage for today is used up, so staff "
                                                               "will answer instead.")
                return
        except Exception as e:
            logger.debug(f"[TicketAI] token check failed: {e}")
        server_ctx = await build_server_info_prompt(db, guild)
        sys_prompt = build_ticket_system_prompt(guild=guild, user=member, server_info=server_ctx,
                                                custom_prompt=cfg.get("ai_system_prompt", ""))
        ctx = ToolContext(bot=self.bot, guild=guild, channel=thread, author=member, interaction=interaction, db=db)
        prompt = f"[Ticket topic: {topic}]\n{reason}" if topic else reason
        async with thread.typing():
            try:
                response_text, tokens, _history = await self.agent.run(
                    ctx=ctx, user_prompt=prompt, system_instruction=sys_prompt, allowed_categories=["support"],
                )
            except Exception as e:
                logger.error(f"Failed to generate opening ReAct AI response: {e}")
                await self._ai_unavailable(thread, staff_role, _ai_failed_text(e))
                return
        if tokens > 0:
            try:
                await db.add_guild_token_usage(guild.id, tokens)
            except Exception as e:
                logger.debug(f"[TicketAI] usage record failed: {e}")
        await self._send_ai_reply(thread, response_text, ctx)
        if not ctx.extra.get("staff_called") and not ctx.extra.get("ticket_closed"):
            await db.update_ticket_ai_state(thread.id, ai_active=True, last_message_by="ai", update_ai_time=True)

    async def _send_ai_reply(self, channel: Any, response_text: str, ctx: ToolContext) -> None:
        if response_text and channel.guild:
            from cogs.ai.ai import sanitize_ai_output
            response_text = sanitize_ai_output(response_text)
        chunks = split_discord_message(response_text) if response_text else []
        for idx, chunk in enumerate(chunks):
            await channel.send(chunk, allowed_mentions=NO_PINGS)
        if ctx.attached_view:
            sent = await channel.send(view=ctx.attached_view)
            if hasattr(ctx.attached_view, "message"):
                ctx.attached_view.message = sent

    async def _ai_unavailable(self, channel: Any, staff_role: Optional[discord.Role], why: str) -> None:
        """The AI can't help: pause it, ping staff inside a card and flip the ticket card to waiting."""
        await self.bot.db_manager.update_ticket_ai_state(channel.id, ai_active=False, last_message_by="user")
        view = notice_view(f"{why}" + (f" {staff_role.mention}" if staff_role else ""), "bell", T.TICKET_ACCENT["called"])
        try:
            await channel.send(view=view, allowed_mentions=discord.AllowedMentions(roles=[staff_role] if staff_role else False,
                                                                                   users=False, everyone=False))
        except discord.HTTPException:
            pass
        await self.refresh_card(channel)

    # --- the card ---

    async def _member_name(self, guild: discord.Guild, user_id: int) -> str:
        m = await resolve_member(guild, user_id)
        return m.display_name if m else "Member"

    async def card_picture(self, guild: discord.Guild, ticket: Dict[str, Any]) -> Optional[discord.File]:
        """The ticket card picture. Dexel Base draws none, so the card is text only."""
        return None

    async def card(self, guild: discord.Guild, ticket: Dict[str, Any], cfg: Dict[str, Any], *,
                   summary: Optional[str] = None, transcript: Optional[Tuple[str, bytes]] = None,
                   for_log: bool = False) -> Tuple[TicketCardView, List[discord.File]]:
        """The card view plus the files it needs (picture, transcript)."""
        files: List[discord.File] = []
        pic = await self.card_picture(guild, ticket)
        if pic:
            files.append(pic)
        if transcript:
            files.append(discord.File(io.BytesIO(transcript[1]), filename=transcript[0]))
        view = TicketCardView(self.bot, ticket, cfg, picture=pic.filename if pic else None, summary=summary,
                              transcript=transcript[0] if transcript else None, for_log=for_log)
        return view, files

    async def refresh_card(self, channel: Any, *, working: Optional[str] = None) -> None:
        """Redraw the ticket's card in place. ``working`` shows a working line and locks the buttons, keeping the
        uploaded picture (the state hasn't changed)."""
        ticket = await self.ticket_row(channel)
        if not ticket or not ticket.get("card_message_id") or ticket["status"] == "closed":
            return
        cfg = await self.bot.db_manager.get_module_config(MODULE, channel.guild.id)
        message = channel.get_partial_message(int(ticket["card_message_id"]))
        try:
            if working:
                await message.edit(view=TicketCardView(self.bot, ticket, cfg, picture=None, working=working),
                                   allowed_mentions=NO_PINGS)
                return
            view, files = await self.card(channel.guild, ticket, cfg)
            await message.edit(view=view, attachments=files, allowed_mentions=NO_PINGS)
        except discord.HTTPException as e:
            logger.debug(f"Ticket card refresh failed in {channel.id}: {e}")

    async def on_card_button(self, interaction: discord.Interaction, custom_id: str) -> None:
        channel, member = interaction.channel, interaction.user
        if custom_id == CLOSE_ID:
            await interaction.response.defer()

            async def closing() -> None:
                await self.refresh_card(channel, working="Closing the ticket and writing the summary...")

            ok, msg = await self.close_ticket(channel, member, kind="components", key="close", on_closing=closing)
            await send_result(interaction, msg, ok=ok)
        elif custom_id == CALL_ID:
            await interaction.response.defer(ephemeral=True, thinking=True)
            ok, msg = await self.call_staff(channel, member)
            await send_result(interaction, msg, ok=ok)
        elif custom_id == CLAIM_ID:
            await interaction.response.defer()
            ok, msg = await self.claim_ticket(channel, member)
            await send_result(interaction, msg, ok=ok)
        elif custom_id == RELEASE_ID:
            await interaction.response.defer()
            ok, msg = await self.release_ticket(channel, member)
            await send_result(interaction, msg, ok=ok)
        elif custom_id == DELETE_ID:
            await self._delete_button(interaction)

    # --- claim / release ---

    async def claim_ticket(self, channel: Any, member: Any) -> Tuple[bool, str]:
        """Staff take the ticket: the card shows who is helping and the AI pauses."""
        ticket, cfg = await self.get_open_ticket(channel)
        if ticket is None:
            return False, self.NOT_A_TICKET
        if not is_staff_or_perm(member, cfg, "claim"):
            return False, "Only ticket staff can claim tickets."
        if ticket.get("claimed_by"):
            return False, f"<@{ticket['claimed_by']}> already has this ticket."
        if not await self.bot.db_manager.claim_ticket_db(channel.id, member.id):
            return False, "Someone claimed this ticket a moment ago."
        await self.refresh_card(channel)
        self.schedule_panel_refresh(channel.guild)
        return True, f"You have ticket {ticket_label(ticket)}. The AI is paused."

    async def release_ticket(self, channel: Any, member: Any) -> Tuple[bool, str]:
        """Give the ticket back to the queue (the claimer, or staff with Manage Channels)."""
        ticket, cfg = await self.get_open_ticket(channel)
        if ticket is None:
            return False, self.NOT_A_TICKET
        if not ticket.get("claimed_by"):
            return False, "No one has claimed this ticket."
        if ticket["claimed_by"] != member.id and not perm_check(member, MODULE, "components", "release")[0]:
            return False, f"Only <@{ticket['claimed_by']}> or someone with Manage Channels can release this ticket."
        await self.bot.db_manager.release_ticket_db(channel.id)
        await self.refresh_card(channel)
        self.schedule_panel_refresh(channel.guild)
        return True, f"Ticket {ticket_label(ticket)} is back in the queue."

    # --- call staff ---

    def staff_call_wait(self, channel_id: int) -> int:
        """Seconds left before staff can be called again in this ticket (0 when allowed)."""
        left = STAFF_CALL_COOLDOWN - (time.monotonic() - self._staff_call_at.get(channel_id, 0.0))
        return int(left) if left > 0 else 0

    async def check_call_staff(self, channel: Any, member: Any) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[str]]:
        """(ticket, config, problem): whether ``member`` may call staff in this ticket right now."""
        ticket, cfg = await self.get_open_ticket(channel)
        if ticket is None:
            return None, None, self.NOT_A_TICKET
        if getattr(member, "id", None) != ticket["user_id"]:
            return None, None, "Only the member who opened the ticket can call staff."
        if ticket.get("claimed_by"):
            return None, None, f"<@{ticket['claimed_by']}> is already helping in this ticket."
        wait = self.staff_call_wait(channel.id)
        if wait:
            return None, None, f"Staff were already called. You can call again in {wait // 60 + 1} min."
        return ticket, cfg, None

    async def call_staff(self, channel: Any, member: Any, *, summary: Optional[str] = None) -> Tuple[bool, str]:
        """Ping the staff role inside a card, pause the AI and flip the ticket card to "Staff called"."""
        ticket, cfg, problem = await self.check_call_staff(channel, member)
        if problem:
            return False, problem
        self._staff_call_at[channel.id] = time.monotonic()
        await self.bot.db_manager.mark_ticket_staff_called(channel.id)
        role = channel.guild.get_role(int(cfg["staff_role_id"])) if cfg.get("staff_role_id") else None
        try:
            await channel.send(view=staff_call_view(member, role, summary or ""),
                               allowed_mentions=discord.AllowedMentions(roles=[role] if role else False, users=False,
                                                                        everyone=False))
        except discord.HTTPException as e:
            logger.warning(f"Staff call card failed in {channel.id}: {e}")
        await self.refresh_card(channel)
        self.schedule_panel_refresh(channel.guild)
        if role and not can_ping_role(channel.guild, channel, role):
            return True, "Staff were called. They were added to this thread, so they get notified."
        return True, "Staff were called. The AI is paused until they reply."

    # --- close / delete ---

    async def close_ticket(self, channel: Any, member: Any, *, kind: str = "commands", key: str = "ticket close",
                           reason: Optional[str] = None, on_closing: Optional[Any] = None) -> Tuple[bool, str]:
        """Close the ticket in ``channel`` for ``member`` (creator, ticket staff or Manage Channels).

        ``on_closing`` is awaited once the checks pass, before the slow summary/transcript work."""
        ticket, cfg = await self.get_open_ticket(channel)
        if ticket is None:
            return False, self.NOT_A_TICKET
        if not can_close_ticket(member, ticket, cfg, kind=kind, key=key):
            return False, "Only the member who opened the ticket or ticket staff can close it."
        if on_closing is not None:
            await on_closing()
        await self.execute_ticket_close(channel, member, reason=reason)
        return True, f"Ticket {ticket_label(ticket)} closed. The summary and transcript are on the card."

    async def _delete_button(self, interaction: discord.Interaction) -> None:
        channel = interaction.channel
        cfg = await self.bot.db_manager.get_module_config(MODULE, interaction.guild.id)
        if not is_staff_or_perm(interaction.user, cfg, "delete_closed"):
            await send_result(interaction, "Only ticket staff can delete tickets.", ok=False)
            return
        from utils.ui import ConfirmationView

        ticket = await self.ticket_row(channel)
        label = ticket_label(ticket) if ticket else "this ticket"
        confirm = T.themeize(ConfirmationView(interaction.user.id, "The thread and its messages are deleted for "
                                              "everyone. The summary and transcript stay in the log channel.",
                                              confirm_label="Delete", title=f"Delete ticket {label}?"), THEME)
        await interaction.response.send_message(view=confirm, ephemeral=True)
        await confirm.wait()
        if confirm.value is not True:
            return
        ok, msg = await self.delete_ticket(channel, interaction.user)
        if not ok:
            await send_result(interaction, msg, ok=False)

    async def delete_ticket(self, channel: Any, member: Any) -> Tuple[bool, str]:
        cfg = await self.bot.db_manager.get_module_config(MODULE, channel.guild.id)
        if not is_staff_or_perm(member, cfg, "delete_closed"):
            return False, "Only ticket staff can delete tickets."
        await self.bot.db_manager.delete_ticket_db(channel.id)
        try:
            await channel.delete(reason=f"Ticket deleted by {member}")
        except discord.HTTPException as e:
            return False, f"Discord didn't let Dexel delete the thread: {e.text or e}"
        return True, "Ticket deleted."

    # --- the panel's live line ---

    def schedule_panel_refresh(self, guild: Optional[discord.Guild]) -> None:
        """Update the panel's live line a few seconds from now (many changes at once make one edit)."""
        if guild is None or guild.id in self._panel_tasks and not self._panel_tasks[guild.id].done():
            return

        async def run() -> None:
            await asyncio.sleep(PANEL_REFRESH_DELAY)
            try:
                cfg = await self.bot.db_manager.get_module_config(MODULE, guild.id)
                await update_posted_panel(self.bot, guild, cfg, picture=False)
            except Exception as e:
                logger.debug(f"Panel live line refresh failed in {guild.id}: {e}")

        self._panel_tasks[guild.id] = asyncio.create_task(run())

    _QUERY_EMBED_CACHE_MAX = 256

    async def _query_embedding(self, query: str) -> Tuple[Optional[List[float]], Optional[str]]:
        """Embed a search query once: repeated questions reuse the vector (small LRU, successes only)."""
        cache = self.__dict__.setdefault("_query_embed_cache", OrderedDict())
        key = (query or "").strip().lower()
        hit = cache.get(key)
        if hit is not None:
            cache.move_to_end(key)
            return hit
        emb, model = await self.llm.get_embedding_with_model(query)
        if emb:
            cache[key] = (emb, model)
            while len(cache) > self._QUERY_EMBED_CACHE_MAX:
                cache.popitem(last=False)
        return emb, model

    async def search_faqs(self, guild_id: int, query: str, limit: int = 3) -> Dict[str, Any]:
        """Semantic search over this server's ticket FAQs, plus its custom server info and general guidance."""
        db = getattr(self.bot, "db_manager", None)
        custom_server_info = ""
        matched: List[Dict[str, Any]] = []
        if db:
            try:
                custom_server_info = await db.get_server_info_text(guild_id) or ""
                faqs = await db.get_ticket_faqs(guild_id)
                if faqs:
                    query_emb, query_model = await self._query_embedding(query)
                    q_words = set((query or "").lower().split())
                    scored = []
                    for f in faqs:
                        faq_emb = None
                        raw_emb = f.get("embedding")
                        if raw_emb:
                            try:
                                faq_emb = json.loads(raw_emb) if isinstance(raw_emb, str) else raw_emb
                            except Exception:
                                pass
                        # Rows from before the model was recorded were made with the first-choice model.
                        faq_model = f.get("embedding_model") or "gemini-embedding-001"
                        if faq_emb and (faq_model != query_model or len(faq_emb) != len(query_emb or [])):
                            faq_emb = None  # different models' vectors can't be compared: use word overlap
                        score = 0.0
                        if query_emb and faq_emb:
                            score = cosine_similarity(query_emb, faq_emb)
                        elif q_words:
                            # Fallback: word overlap when an embedding is missing
                            target_words = set((f["question"] + " " + f["answer"]).lower().split())
                            score = len(q_words & target_words) / len(q_words)
                        scored.append({"id": f["id"], "question": f["question"], "answer": f["answer"], "relevance_score": round(score, 3)})
                    scored.sort(key=lambda x: x["relevance_score"], reverse=True)
                    matched = scored[:limit]
            except Exception as e:
                logger.error(f"[Tickets.search_faqs] FAQ lookup failed: {e}")

        guidance = {
            "bot_overview": "Dexel is a multi-purpose Discord bot with an AI assistant, tickets, moderation, music and server utilities.",
            "ticket_commands": "Admins set up tickets with `/ticket setup`. Members and staff close a ticket with `/ticket close` or the Close button.",
            "ai_features": "Use `/ai chat` for direct AI help, `/ai usage` to see the daily AI usage and `/ai config` for AI settings.",
            "moderation_commands": "Moderation commands include `/warn`, `/timeout`, `/kick`, `/ban`, `/nuke`, `/slowmode` and `/modlogs`.",
        }
        return {
            "query": query,
            "matched_server_faqs": matched,
            "server_custom_info": custom_server_info or "No custom server FAQ stored.",
            "general_guidance": guidance,
        }

    async def get_ticket_info(self, channel: Any) -> Dict[str, Any]:
        """Who opened the ticket in this channel, when, its state and the server's ticket settings."""
        ticket, cfg = await self.get_open_ticket(channel)
        if ticket is None:
            return {"error": "This channel is not an active ticket."}
        guild = channel.guild
        creator = await resolve_member(guild, ticket["user_id"]) if hasattr(guild, "get_member") else None
        staff_role = guild.get_role(cfg["staff_role_id"]) if cfg and cfg.get("staff_role_id") else None
        auto_close = int(cfg.get("auto_close_seconds") or 0) if cfg else 0
        created = ticket.get("created_at")
        return {
            "ticket": f"Ticket {ticket_label(ticket)}",
            "topic": ticket.get("topic"),
            "creator": f"@{creator.display_name}" if creator else None,
            "creator_user_id": str(ticket["user_id"]),
            "status": ticket_state(ticket),
            "claimed_by": f"<@{ticket['claimed_by']}>" if ticket.get("claimed_by") else None,
            "ai_replies_active": bool(ticket.get("ai_active")),
            "opened": f"<t:{int(created.timestamp())}:R>" if hasattr(created, "timestamp") else None,
            "auto_close": format_duration_display(auto_close),
            "staff_role": f"@{staff_role.name}" if staff_role else None,
        }

    @app_commands.command(name="setup", description="Set up tickets: channel, staff role, topics, panel and FAQs")
    @command_cooldown(1, 3.0)
    @require_perm(MODULE, "ticket setup")
    @require_bot_in_guild()
    async def ticket_setup_cmd(self, interaction: discord.Interaction) -> None:
        """Open the tickets setup panel (public; results are sent ephemerally)."""
        if not interaction.guild:
            await send_result(interaction, "Run this in a server.", ok=False)
            return
        if not getattr(self.bot, "db_manager", None):
            await send_result(interaction, "The database is unavailable right now. Try again in a moment.", ok=False)
            return
        from cogs.tickets.tickets_ui import TicketsSetupPanel

        await TicketsSetupPanel.open(interaction, self.bot)

    @app_commands.command(name="close", description="Close the ticket you are in")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def ticket_close(self, interaction: discord.Interaction) -> None:
        """Close command executable inside a ticket channel."""
        if not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)) or not interaction.guild:
            await send_result(interaction, "Use this inside a ticket thread.", ok=False)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = interaction.channel

        async def closing() -> None:
            await self.refresh_card(channel, working="Closing the ticket and writing the summary...")

        ok, msg = await self.close_ticket(channel, interaction.user, on_closing=closing)
        await send_result(interaction, msg, ok=ok)

    async def _summary(self, channel: Any, ticket: Dict[str, Any], messages: List[discord.Message]) -> str:
        formatted = format_messages(messages)
        if not formatted.strip():
            return "**Issue**\nNo messages were written in this ticket."
        if len(formatted) > ROUGH_TOKEN_LIMIT:
            formatted = formatted[-ROUGH_TOKEN_LIMIT:]
        server_ctx = await build_server_info_prompt(self.bot.db_manager, channel.guild)
        opening = f"Topic: {ticket.get('topic')}\n" if ticket.get("topic") else ""
        opening += f"Reason given when opening: {ticket.get('reason')}\n" if ticket.get("reason") else ""
        prompt = (
            "You summarise Discord support tickets for staff and for the member.\n"
            f"{server_ctx}\n\n"
            "Write a short, plain summary in exactly these three parts, one or two sentences each, no dashes:\n"
            "**Issue**\n<what the member needed>\n\n"
            "**What was done**\n<what the AI or staff answered or did>\n\n"
            "**Outcome**\n<how it ended>\n\n"
            f"{opening}Transcript:\n{formatted}\n\nSummary:"
        )
        try:
            res, _ = await self.llm.askllm(prompt, include_safety_prompt=False)
        except Exception as e:
            logger.warning(f"Ticket summary failed: {e}")
            res = None
        text = res if isinstance(res, str) and res.strip() else "**Issue**\nThe summary couldn't be written. The transcript has everything."
        from cogs.ai.ai import sanitize_ai_output
        text = sanitize_ai_output(text)
        return text.strip()

    async def execute_ticket_close(self, channel: Union[discord.TextChannel, discord.Thread],
                                   closed_by: Union[discord.User, discord.Member], reason: Optional[str] = None) -> None:
        """Close: lock the thread, write the summary and transcript, show them on the card, then send the same card
        to the log channel and the member's DM in parallel."""
        db = getattr(self.bot, "db_manager", None)
        if not db or not channel.guild:
            return
        guild = channel.guild
        if not await db.close_ticket_db(channel.id, closed_by.id):   # atomic: one summary, one DM, one log post
            return
        self.ticket_histories.pop(channel.id, None)
        self.inactivity_warned.discard(channel.id)
        cfg = await db.get_module_config(MODULE, guild.id)
        ticket = await self.ticket_row(channel) or {}

        messages: List[discord.Message] = []
        try:
            async for msg in channel.history(limit=500, oldest_first=True):
                messages.append(msg)
        except discord.HTTPException:
            pass
        summary = await self._summary(channel, ticket, messages)
        if reason and reason.strip():
            summary += f"\n-# Closed because: {discord.utils.escape_mentions(reason.strip())[:200]}"

        from utils.ticket_transcript import build as build_transcript

        opener = await resolve_member(guild, ticket.get("user_id")) or self.bot.get_user(ticket.get("user_id") or 0)
        served = await resolve_member(guild, ticket["claimed_by"]) if ticket.get("claimed_by") else None
        text = build_transcript(
            server=guild.name, label=ticket_label(ticket), topic=ticket.get("topic") or "",
            reason=ticket.get("reason") or "", opener=opener, opened_at=ticket.get("created_at"), closer=closed_by,
            closed_at=ticket.get("closed_at"), served_by=served, messages=messages,
            bot_id=self.bot.user.id if self.bot.user else None,
        )
        transcript = (f"transcript-{ticket_label(ticket)}.txt", text.encode("utf-8"))

        # Lock and rename after reading the history (a locked thread still reads fine).
        new_name = f"closed-{channel.name.replace('closed-', '')}"[:100]
        try:
            if isinstance(channel, discord.Thread):
                await channel.edit(name=new_name, locked=True)
            else:
                await channel.set_permissions(guild.default_role, send_messages=False, read_messages=False)
                await channel.edit(name=new_name)
        except discord.HTTPException as e:
            logger.warning(f"Failed locking/renaming closed ticket {channel.id}: {e}")

        # 1. the card in the ticket (edited in place; a ticket from before cards gets a new one)
        view, files = await self.card(guild, ticket, cfg, summary=summary, transcript=transcript)
        try:
            if ticket.get("card_message_id"):
                await channel.get_partial_message(int(ticket["card_message_id"])).edit(
                    view=view, attachments=files, allowed_mentions=NO_PINGS)
            else:
                await channel.send(view=view, files=files, allowed_mentions=NO_PINGS)
        except discord.HTTPException as e:
            logger.warning(f"Closed card failed in {channel.id}: {e}")

        # 2 and 3. the log channel and the member's DM, at the same time
        async def to_log() -> None:
            cid = cfg.get("log_channel_id")
            if not cid:
                return
            log_ch = guild.get_channel(int(cid))
            if not isinstance(log_ch, discord.TextChannel):
                return
            v, f = await self.card(guild, ticket, cfg, summary=summary, transcript=transcript, for_log=True)
            try:
                await log_ch.send(view=v, files=f, allowed_mentions=NO_PINGS)
            except (discord.NotFound, discord.Forbidden):
                await db.update_module_config(MODULE, guild.id, log_channel_id=None)
            except discord.HTTPException as e:
                logger.warning(f"Ticket log post failed in {cid}: {e}")

        async def to_member() -> None:
            uid = ticket.get("user_id")
            if not uid:
                return
            try:
                user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
                v, f = await self.card(guild, ticket, cfg, summary=summary, transcript=transcript, for_log=True)
                await user.send(view=v, files=f, allowed_mentions=NO_PINGS)
            except discord.HTTPException:
                logger.info(f"Could not DM the ticket summary to {uid}")

        await asyncio.gather(to_log(), to_member())
        self.schedule_panel_refresh(guild)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Ticket messages: staff replies claim the ticket and pause the AI; the member's messages get AI answers."""
        if message.author.bot or not message.guild or not isinstance(message.channel, (discord.TextChannel, discord.Thread)):
            return
        if getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(message.guild.id, "tickets"):
                return
        if not self.bot.db_manager:
            return
        if not await self.bot.db_manager.is_open_ticket_channel(message.channel.id):
            return  # not a ticket: no database read for ordinary chat
        ticket = await self.bot.db_manager.get_ticket_by_channel(message.channel.id)
        if not ticket or ticket["status"] != "open":
            return
        cfg = await self.bot.db_manager.get_module_config(MODULE, message.guild.id)
        if not cfg:
            return
        bot_member = message.guild.me
        if bot_member:
            perms = message.channel.permissions_for(bot_member)
            if not (perms.view_channel and perms.send_messages):
                return

        is_staff = False
        if message.author.id != ticket["user_id"] and isinstance(message.author, discord.Member):
            is_staff = message.author.guild_permissions.administrator or is_ticket_staff(message.author, cfg)

        self.inactivity_warned.discard(message.channel.id)
        await self.bot.db_manager.touch_ticket_activity(message.channel.id, last_message_by="staff" if is_staff else "user")

        if is_staff:
            changed = False
            if not ticket.get("claimed_by"):
                # The first staff reply claims the ticket, so the card says who is helping.
                changed = await self.bot.db_manager.claim_ticket_db(message.channel.id, message.author.id)
            if ticket["ai_active"]:
                await self.bot.db_manager.update_ticket_ai_state(message.channel.id, ai_active=False, last_message_by="staff")
                await message.channel.send(view=notice_view("The AI is paused because staff replied.", "ai",
                                                            T.TICKET_ACCENT["serving"]))
                changed = True
            if changed:
                await self.refresh_card(message.channel)
                self.schedule_panel_refresh(message.guild)
            return

        if not (message.author.id == ticket["user_id"] and ticket["ai_active"] and cfg["ai_enabled"]):
            return
        from cogs.ai.ai import extract_message_audio_transcription, extract_message_images

        images_parts, audio_text = await asyncio.gather(
            extract_message_images(message),
            extract_message_audio_transcription(message),
        )
        raw_prompt = message.content or ""
        if audio_text:
            prompt = f"[MESSAGE CONTENT (Spoke via Audio/Voice Message)]:\n\"{audio_text}\""
            if raw_prompt:
                prompt += f"\n\n[Accompanying Text Typed by User]: {raw_prompt}"
        else:
            prompt = raw_prompt
        if not prompt and images_parts:
            prompt = "Please inspect this media."
        if not prompt and not images_parts:
            return
        try:
            from utils.censor import resolve_censor_mode
            await resolve_censor_mode(self.bot, message.guild.id)
        except Exception:
            pass

        staff_role = message.guild.get_role(int(cfg["staff_role_id"])) if cfg.get("staff_role_id") else None
        server_ctx = await build_server_info_prompt(self.bot.db_manager, message.guild)
        sys_prompt = build_ticket_system_prompt(guild=message.guild, user=message.author, server_info=server_ctx,
                                                custom_prompt=cfg.get("ai_system_prompt", ""))
        ctx = ToolContext(bot=self.bot, guild=message.guild, channel=message.channel, author=message.author,
                          message=message, db=self.bot.db_manager)
        history = await self.get_or_build_history(message.channel)
        try:
            usage = await self.bot.db_manager.get_guild_daily_token_usage(message.guild.id)
            if usage.get("remaining", 0) <= 0:
                await self._ai_unavailable(message.channel, staff_role, "The server's AI usage for today is used up, so "
                                                                        "staff will answer instead.")
                return
        except Exception as e:
            logger.debug(f"[TicketAI] token check failed: {e}")

        async with message.channel.typing():
            try:
                response_text, tokens, updated_history = await self.agent.run(
                    ctx=ctx, user_prompt=prompt, system_instruction=sys_prompt, chat_history=history,
                    images=images_parts if images_parts else None, allowed_categories=["support"],
                )
            except Exception as e:
                logger.error(f"Error in Ticket ReAct AI agent runner: {e}", exc_info=True)
                await self._ai_unavailable(message.channel, staff_role, _ai_failed_text(e))
                return
        if tokens > 0:
            try:
                await self.bot.db_manager.add_guild_token_usage(message.guild.id, tokens)
            except Exception as e:
                logger.debug(f"[TicketAI] usage record failed: {e}")
        self.ticket_histories[message.channel.id] = deque(updated_history, maxlen=20)

        # Safety net: the member asked for a person in words but the AI didn't call staff.
        user_text = message.content.lower()
        staff_words = ("call staff", "call the staff", "call a staff", "need staff", "get staff", "notify staff",
                       "human staff", "speak to staff", "talk to staff", "contact staff", "request staff", "call human",
                       "get a human", "real person", "talk to a person", "call admin", "get admin", "ping staff",
                       "ping admin")
        if not ctx.extra.get("staff_called") and any(k in user_text for k in staff_words):
            ok, _ = await self.call_staff(message.channel, message.author, summary="The member asked for a person.")
            if ok:
                ctx.extra["staff_called"] = True

        await self._send_ai_reply(message.channel, response_text, ctx)
        if not ctx.extra.get("staff_called") and not ctx.extra.get("ticket_closed"):
            await self.bot.db_manager.update_ticket_ai_state(message.channel.id, ai_active=True, last_message_by="ai",
                                                             update_ai_time=True)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """Clean up DB ticket state and history cache if channel is deleted manually."""
        self.ticket_histories.pop(channel.id, None)
        if self.bot.db_manager:
            await self.bot.db_manager.delete_ticket_db(channel.id)

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        """Clean up DB ticket state when a ticket thread is deleted, cached or not (archived threads fall out of
        the cache, and a stale "open" row would block the member from opening a new ticket)."""
        self.ticket_histories.pop(payload.thread_id, None)
        if self.bot.db_manager:
            await self.bot.db_manager.delete_ticket_db(payload.thread_id)
            guild = self.bot.get_guild(payload.guild_id)
            if guild:
                self.schedule_panel_refresh(guild)

    @tasks.loop(minutes=1)
    async def auto_close_loop(self) -> None:
        """Every minute: warn idle tickets at 70% of the auto-close time, close them at 100%."""
        if not self.bot.db_manager:
            return
        try:
            rows = await self.bot.db_manager.get_inactive_tickets()
        except Exception as e:
            logger.error(f"Error loading tickets for auto-close: {e}")
            return
        for rec in rows:
            # One ticket's failure never stops the others.
            try:
                await self._auto_close_one(rec)
            except Exception as e:
                logger.warning(f"Auto-close of ticket {rec.get('channel_id')} failed: {e}")

    async def _auto_close_one(self, rec: Any) -> None:
        channel = self.bot.get_channel(rec["channel_id"])
        if not channel:
            try:
                channel = await self.bot.fetch_channel(rec["channel_id"])
            except discord.NotFound:
                channel = None
            except Exception:
                return  # Discord trouble: try again next minute, keep the ticket
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            self.ticket_histories.pop(rec["channel_id"], None)
            self.inactivity_warned.discard(rec["channel_id"])
            await self.bot.db_manager.delete_ticket_db(rec["channel_id"])
            return
        timeout = rec["auto_close_seconds"]
        if not timeout or timeout <= 0:
            return
        if not await self.bot.guild_registry.is_config_active(rec["guild_id"], "tickets"):
            return
        elapsed = rec.get("elapsed_seconds") or 0
        if elapsed >= timeout:
            self.inactivity_warned.discard(channel.id)
            try:
                await channel.send(view=notice_view(f"Closing: no replies for {format_duration_human(timeout)}.",
                                                    "closed", T.TICKET_ACCENT["closed"]))
            except discord.HTTPException:
                pass  # close it anyway
            await self.execute_ticket_close(channel, self.bot.user)
        elif elapsed >= 0.7 * timeout and channel.id not in self.inactivity_warned:
            left = format_duration_human(max(0, int(timeout - elapsed)))
            self.inactivity_warned.add(channel.id)
            await channel.send(view=notice_view(
                f"**Still need help?** This ticket closes in about {left} if no one replies. Send a message "
                "to keep it open.", "waiting", T.TICKET_ACCENT["called"], animated=True))

    @auto_close_loop.before_loop
    async def before_auto_close(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Tickets(bot))
    # Persistent views: posted panels and ticket cards keep working after a restart.
    bot.add_view(TicketPanelView(bot))
    bot.add_view(TicketCardView(bot))
