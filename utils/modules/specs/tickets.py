"""Tickets spec and its 1-click target stage.

Target:
  1. A ticket channel: the configured one, else a channel named like #support / #tickets, else a new
     "Tickets" category with #support (members can read it and open tickets, only Dexel posts).
  2. Dexel can open private threads there.
  3. A staff role: the configured one, else the highest role named like staff / mod / support. With none,
     the plan stops and asks the admin to pick one (never invents a role).
  4. A log channel: the configured one, else #ticket-logs, else a new private #ticket-logs (staff and Dexel).
  5. The ticket panel posted in the panel channel (the ticket channel unless one is picked).
  6. Tickets configGate on.

Presets (from the AI or a caller): ``preset_channel`` (ticket channel), ``preset_staff_role``,
``preset_log_channel``, ``preset_panel_channel`` in ``ctx.state``.
"""

from __future__ import annotations

from typing import Any, Optional

import discord

from utils.modules.spec import Field, ModuleSpec
from utils.modules.stage import (
    CHANGE,
    OK,
    StageCheck,
    StageContext,
    StageError,
    StageItem,
    TargetStage,
    gate_item,
    missing_channel_perms,
    missing_guild_perms,
)

REASON = "Tickets 1-click setup"
CATEGORY_NAME = "Tickets"
TICKET_CHANNEL_NAME = "support"
LOG_CHANNEL_NAME = "ticket-logs"
TICKET_CHANNEL_NAMES = ("support", "tickets", "ticket", "create-ticket", "open-a-ticket")
STAFF_ROLE_WORDS = ("staff", "mod", "support")
POST_PERMS = ("view_channel", "send_messages", "embed_links")
THREAD_PERMS = ("view_channel", "send_messages", "embed_links", "read_message_history",
                "create_private_threads", "send_messages_in_threads", "manage_threads")
DEFAULT_TITLE = "Support"
DEFAULT_TEXT = "Ask a question or report a problem. You get a private thread with staff."
NO_STAFF_ROLE = "No staff role found. Pick one in Settings (or name it in the request), then try again."


def _text(ch: Any) -> Optional[discord.TextChannel]:
    return ch if isinstance(ch, discord.TextChannel) else None


def configured_channel(guild: discord.Guild, cid: Any) -> Optional[discord.TextChannel]:
    return _text(guild.get_channel(int(cid))) if cid else None


def find_staff_role(guild: discord.Guild) -> Optional[discord.Role]:
    """Highest assignable role whose name contains staff / mod / support."""
    found = [
        r for r in getattr(guild, "roles", [])
        if not r.is_default() and not getattr(r, "managed", False)
        and any(w in r.name.lower() for w in STAFF_ROLE_WORDS)
    ]
    return max(found, key=lambda r: r.position) if found else None


def staff_role_for(guild: discord.Guild, cfg: dict, preset: Any = None) -> Optional[discord.Role]:
    """The role 1-click setup would use: preset, configured, else found by name."""
    if preset is not None:
        return preset
    rid = cfg.get("staff_role_id")
    role = guild.get_role(int(rid)) if rid else None
    return role or find_staff_role(guild)


# --- 1. ticket channel -------------------------------------------------------------------------

async def _check_channel(ctx: StageContext) -> StageCheck:
    preset = ctx.state.get("preset_channel")
    if preset is not None:
        if not isinstance(preset, discord.TextChannel):
            raise StageError("Pick a text channel for tickets (each ticket is a private thread in it).")
        ctx.state["channel"] = preset
        if ctx.cfg.get("ticket_channel_id") == preset.id:
            return StageCheck(OK, f"Ticket channel: {preset.mention}")
        return StageCheck(CHANGE, f"Use {preset.mention} as the ticket channel")
    ch = configured_channel(ctx.guild, ctx.cfg.get("ticket_channel_id"))
    if ch:
        ctx.state["channel"] = ch
        return StageCheck(OK, f"Ticket channel: {ch.mention}")
    named = next((c for c in ctx.guild.text_channels if c.name.lower() in TICKET_CHANNEL_NAMES), None)
    if named:
        ctx.state["channel"] = named
        return StageCheck(CHANGE, f"Use {named.mention} as the ticket channel")
    ctx.state["create"] = True
    return StageCheck(CHANGE, f"Create a {CATEGORY_NAME} category with #{TICKET_CHANNEL_NAME} for the ticket panel")


def _channel_perms(ctx: StageContext):
    return missing_guild_perms(ctx.guild, ("manage_channels",)) if ctx.state.get("create") else []


async def _apply_channel(ctx: StageContext) -> str:
    guild = ctx.guild
    ch = ctx.state.get("channel")
    updates = {}
    if ctx.state.get("create"):
        category = discord.utils.find(lambda c: c.name.lower() == CATEGORY_NAME.lower(), guild.categories)
        if category is None:
            category = await guild.create_category(CATEGORY_NAME, reason=REASON)
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=True, read_message_history=True,
                                                            send_messages=False, send_messages_in_threads=True),
            guild.me: discord.PermissionOverwrite(**{p: True for p in THREAD_PERMS}),
        }
        topic = "Open a ticket below to talk to staff in private."
        try:
            ch = await guild.create_text_channel(TICKET_CHANNEL_NAME, category=category, overwrites=overwrites,
                                                 topic=topic, reason=REASON)
        except discord.Forbidden:
            # Overwrites can need Manage Roles; a plain channel still works for tickets.
            ch = await guild.create_text_channel(TICKET_CHANNEL_NAME, category=category, topic=topic, reason=REASON)
        ctx.state["channel"] = ch
        ctx.state["category"] = category
        ctx.state["create"] = False
        updates["category_id"] = category.id
    if ch is None:
        raise StageError("No ticket channel to use.")
    updates["ticket_channel_id"] = ch.id
    if not updates.get("category_id") and getattr(ch, "category_id", None):
        updates["category_id"] = ch.category_id
    await ctx.db.update_module_config("tickets", guild.id, **updates)
    ctx.cfg.update(updates)
    return f"Ticket channel set to {ch.mention}"


# --- 2. Dexel can open threads -----------------------------------------------------------------

async def _check_access(ctx: StageContext) -> StageCheck:
    if ctx.state.get("create"):
        return StageCheck(OK, "Dexel can open tickets in the new channel")
    ch = ctx.state.get("channel")
    if not missing_channel_perms(ctx.guild, ch, THREAD_PERMS):
        return StageCheck(OK, f"Dexel can open tickets in {ch.mention}")
    return StageCheck(CHANGE, f"Let Dexel open private threads in {ch.mention}")


def _access_perms(ctx: StageContext):
    return missing_guild_perms(ctx.guild, ("manage_channels", "manage_roles"))


async def _apply_access(ctx: StageContext) -> str:
    from utils.channel_setup import ChannelSetupError, ensure_access

    ch = ctx.state.get("channel")
    try:
        await ensure_access(ch, ctx.guild.me, THREAD_PERMS, reason=REASON)
    except ChannelSetupError as e:
        raise StageError(str(e).replace("**", ""))
    return f"Dexel can open tickets in {ch.mention}"


# --- 3. staff role -----------------------------------------------------------------------------

async def _check_staff(ctx: StageContext) -> StageCheck:
    preset = ctx.state.get("preset_staff_role")
    if preset is not None and (not isinstance(preset, discord.Role) or preset.is_default()):
        raise StageError("Pick a staff role (not @everyone).")
    role = staff_role_for(ctx.guild, ctx.cfg, preset)
    if role is None:
        raise StageError(NO_STAFF_ROLE)
    ctx.state["staff_role"] = role
    if ctx.cfg.get("staff_role_id") == role.id:
        return StageCheck(OK, f"Staff role: {role.mention}")
    return StageCheck(CHANGE, f"Use {role.mention} as the staff role")


async def _apply_staff(ctx: StageContext) -> str:
    role = ctx.state["staff_role"]
    await ctx.db.update_module_config("tickets", ctx.guild.id, staff_role_id=role.id)
    ctx.cfg["staff_role_id"] = role.id
    return f"Staff role set to {role.mention}"


# --- 4. log channel ----------------------------------------------------------------------------

async def _check_log(ctx: StageContext) -> StageCheck:
    preset = ctx.state.get("preset_log_channel")
    if preset is not None and not isinstance(preset, discord.TextChannel):
        raise StageError("Pick a text channel for ticket logs.")
    ch = preset or configured_channel(ctx.guild, ctx.cfg.get("log_channel_id"))
    is_set = ch is not None and ctx.cfg.get("log_channel_id") == ch.id
    if ch is None:
        ch = next((c for c in ctx.guild.text_channels if c.name.lower() == LOG_CHANNEL_NAME), None)
    if ch is None:
        ctx.state["create_log"] = True
        return StageCheck(CHANGE, f"Create a private #{LOG_CHANNEL_NAME} (staff only) for ticket summaries")
    ctx.state["log_channel"] = ch
    if missing_channel_perms(ctx.guild, ch, POST_PERMS):
        ctx.state["log_access"] = True
        return StageCheck(CHANGE, f"Let Dexel post ticket logs in {ch.mention}")
    if is_set:
        return StageCheck(OK, f"Log channel: {ch.mention}")
    return StageCheck(CHANGE, f"Use {ch.mention} for ticket logs")


def _log_perms(ctx: StageContext):
    if ctx.state.get("create_log") or ctx.state.get("log_access"):
        return missing_guild_perms(ctx.guild, ("manage_channels", "manage_roles"))
    return []


async def _apply_log(ctx: StageContext) -> str:
    guild = ctx.guild
    ch = ctx.state.get("log_channel")
    if ctx.state.get("create_log"):
        staff = ctx.state.get("staff_role")
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(**{p: True for p in POST_PERMS}),
        }
        if staff is not None:
            overwrites[staff] = discord.PermissionOverwrite(view_channel=True, read_message_history=True)
        ticket_ch = ctx.state.get("channel")
        category = ctx.state.get("category") or getattr(ticket_ch, "category", None)
        ch = await guild.create_text_channel(LOG_CHANNEL_NAME, category=category, overwrites=overwrites, reason=REASON)
        ctx.state["log_channel"] = ch
    elif ctx.state.get("log_access"):
        from utils.channel_setup import ChannelSetupError, ensure_access

        try:
            await ensure_access(ch, guild.me, POST_PERMS, reason=REASON)
        except ChannelSetupError as e:
            raise StageError(str(e).replace("**", ""))
    if ch is None:
        raise StageError("No log channel to use.")
    await ctx.db.update_module_config("tickets", guild.id, log_channel_id=ch.id)
    ctx.cfg["log_channel_id"] = ch.id
    return f"Ticket logs go to {ch.mention}"


# --- 5. the panel ------------------------------------------------------------------------------

async def _panel_message_exists(ctx: StageContext) -> bool:
    ch = configured_channel(ctx.guild, ctx.cfg.get("panel_channel_id"))
    mid = ctx.cfg.get("panel_message_id")
    if ch is None or not mid:
        return False
    try:
        await ch.fetch_message(int(mid))
        return True
    except discord.NotFound:
        return False
    except discord.HTTPException:
        return True  # can't check (no history access): don't post a second panel


async def _check_panel(ctx: StageContext) -> StageCheck:
    preset = ctx.state.get("preset_panel_channel")
    if preset is not None and not isinstance(preset, discord.TextChannel):
        raise StageError("Pick a text channel for the ticket panel.")
    if preset is None and await _panel_message_exists(ctx):
        return StageCheck(OK, f"Ticket panel posted in <#{ctx.cfg.get('panel_channel_id')}>")
    if preset is not None and preset.id == ctx.cfg.get("panel_channel_id") and await _panel_message_exists(ctx):
        return StageCheck(OK, f"Ticket panel posted in {preset.mention}")
    ctx.state["panel_channel"] = preset
    target = preset or ctx.state.get("channel")
    where = target.mention if target is not None else f"#{TICKET_CHANNEL_NAME}"
    return StageCheck(CHANGE, f"Post the ticket panel in {where}")


def _panel_perms(ctx: StageContext):
    preset = ctx.state.get("panel_channel")
    if preset is None or preset is ctx.state.get("channel"):
        return []  # the ticket channel: step 2 already covers posting there
    return missing_channel_perms(ctx.guild, preset, POST_PERMS)


async def _apply_panel(ctx: StageContext) -> str:
    from cogs.tickets.tickets import post_ticket_panel

    ch = ctx.state.get("panel_channel") or ctx.state.get("channel")
    if ch is None:
        raise StageError("No channel to post the ticket panel in.")
    await post_ticket_panel(ctx.bot, ch, ctx.cfg)
    ctx.cfg["panel_channel_id"] = ch.id
    return f"Ticket panel posted in {ch.mention}"


STAGE = TargetStage(items=(
    StageItem("channel", _check_channel, _apply_channel, _channel_perms),
    StageItem("access", _check_access, _apply_access, _access_perms),
    StageItem("staff", _check_staff, _apply_staff),
    StageItem("log", _check_log, _apply_log, _log_perms),
    StageItem("panel", _check_panel, _apply_panel, _panel_perms),
    gate_item("tickets", "Tickets"),
))

SPEC = ModuleSpec(
    key="tickets",
    title="Tickets",
    table="ticket_configs",
    setup_command="ticket setup",
    has_updated_at=False,
    fields=(
        Field("ticket_channel_id", "channel", "Ticket channel", keep_on_reset=True),
        Field("category_id", "channel", "Ticket category", keep_on_reset=True),
        Field("staff_role_id", "role", "Staff role", keep_on_reset=True),
        Field("log_channel_id", "channel", "Log channel", keep_on_reset=True),
        Field("panel_channel_id", "channel", "Panel channel", keep_on_reset=True),
        Field("panel_message_id", "int", "Posted panel", keep_on_reset=True),
        Field("embed_title", "text", "Panel title", default=DEFAULT_TITLE, max_len=256),
        Field("embed_description", "text", "Panel text", default=DEFAULT_TEXT, max_len=2000,
              help="Shown on the panel and at the top of each ticket"),
        Field("topics", "topics", "Topics", default=[], max=25, max_len=100,
              help="Up to 25. Members pick one when they open a ticket"),
        Field("ai_enabled", "bool", "AI replies", default=True),
        Field("ai_system_prompt", "text", "AI instructions", default="", max_len=4000, allow_empty=True,
              help="Extra instructions for the ticket AI"),
        Field("auto_close_seconds", "int", "Auto-close", default=86400, min=0, max=604800),
        Field("max_open", "int", "Open tickets per member", default=1, min=1, max=10),
    ),
    is_ready=lambda cfg: bool(cfg.get("ticket_channel_id") and cfg.get("staff_role_id")),
    stage=STAGE,
)
