"""AutoLog spec and its 1-click target stage.

Target: a log channel (the configured one, else one named like #mod-log / #logs, else a new private
#mod-logs only staff and Dexel can see) where Dexel can post cards, the key detectors on, and the
AutoLog configGate on. Voice and invite detectors are left as they are (they are noisy).
"""

from __future__ import annotations

from typing import Any, List, Optional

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

POST_PERMS = ("view_channel", "send_messages", "embed_links")
LOG_CHANNEL_NAME = "mod-logs"
LOG_CHANNEL_NAMES = {"mod-log", "mod-logs", "modlog", "modlogs", "logs", "log", "audit-log", "audit-logs",
                     "server-log", "server-logs", "dexel-logs"}
REASON = "AutoLog 1-click setup"
TOPIC = "Server logs from Dexel AutoLog. Only staff can see this channel."
STAFF_PERMS = ("manage_guild", "ban_members", "kick_members", "moderate_members", "manage_messages")

# (page key, title, ((column, label), ...)) in the order the panel shows them.
CATEGORIES = (
    ("moderation", "Moderation", (
        ("log_bans", "Bans"),
        ("log_kicks", "Kicks"),
        ("log_timeouts", "Timeouts"),
        ("log_unbans", "Unbans"),
        ("log_warns", "Warnings"),
        ("log_slowmode", "Slowmode"),
        ("log_automod", "AutoMod"),
    )),
    ("members", "Members", (
        ("log_member_joins", "Joins"),
        ("log_member_leaves", "Leaves"),
        ("log_member_role_changes", "Member roles"),
        ("log_member_nick_changes", "Nicknames"),
    )),
    ("messages", "Messages", (
        ("log_message_deletes", "Deleted messages"),
        ("log_message_edits", "Edited messages"),
        ("log_bulk_deletes", "Bulk deletes"),
    )),
    ("server", "Server", (
        ("log_channel_updates", "Channel changes"),
        ("log_role_updates", "Role changes"),
        ("log_server_updates", "Server settings"),
        ("log_invite_events", "Invites"),
    )),
    ("voice", "Voice", (
        ("log_voice_events", "Voice joins and leaves"),
    )),
)
DETECTORS = tuple(key for _, _, items in CATEGORIES for key, _ in items)
NOISY = ("log_invite_events", "log_voice_events")
KEY_DETECTORS = tuple(k for k in DETECTORS if k not in NOISY)


def get_any_channel(guild: Any, channel_id: Any) -> Any:
    """Text channel or thread by ID (threads aren't returned by get_channel)."""
    if not channel_id:
        return None
    getter = getattr(guild, "get_channel_or_thread", None) or guild.get_channel
    return getter(int(channel_id))


def is_log_channel(ch: Any) -> bool:
    return isinstance(ch, (discord.TextChannel, discord.Thread))


def find_log_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    """An existing channel that looks like a log channel (#mod-log, #logs, ...)."""
    for ch in guild.text_channels:
        name = ch.name.lower()
        if name in LOG_CHANNEL_NAMES or "mod-log" in name or "modlog" in name:
            return ch
    return None


def _staff_roles(guild: discord.Guild) -> List[discord.Role]:
    roles = [
        r for r in getattr(guild, "roles", [])
        if not r.is_default() and not r.managed and not r.permissions.administrator
        and any(getattr(r.permissions, p, False) for p in STAFF_PERMS)
    ]
    return sorted(roles, key=lambda r: r.position, reverse=True)[:10]


async def create_log_channel(guild: discord.Guild, reason: str = REASON) -> discord.TextChannel:
    """Private #mod-logs: hidden from @everyone, readable by staff roles, Dexel can post."""
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True,
                                              attach_files=True, read_message_history=True),
    }
    for role in _staff_roles(guild):
        overwrites[role] = discord.PermissionOverwrite(view_channel=True, read_message_history=True)
    try:
        return await guild.create_text_channel(LOG_CHANNEL_NAME, overwrites=overwrites, topic=TOPIC, reason=reason)
    except discord.Forbidden:
        raise StageError(f"Dexel couldn't create #{LOG_CHANNEL_NAME}. It needs Manage Channels.")


async def ensure_post_access(ch: Any, me: Any, reason: str = REASON) -> None:
    """Let Dexel post cards in `ch` (a thread's access comes from its parent channel)."""
    from utils.channel_setup import ChannelSetupError, ensure_access

    target = ch.parent if isinstance(ch, discord.Thread) and ch.parent else ch
    try:
        await ensure_access(target, me, POST_PERMS, reason=reason)
    except ChannelSetupError as e:
        raise StageError(str(e).replace("**", ""))


# --- stage items ---------------------------------------------------------------------------

async def _check_channel(ctx: StageContext) -> StageCheck:
    preset = ctx.state.get("preset_channel")
    current_id = ctx.cfg.get("channel_id")
    if preset is not None:
        if not is_log_channel(preset):
            raise StageError("Pick a text channel or thread for the logs.")
        ctx.state["channel"] = preset
        if current_id == preset.id:
            return StageCheck(OK, f"Log channel: {preset.mention}")
        return StageCheck(CHANGE, f"Use {preset.mention} as the log channel")
    current = get_any_channel(ctx.guild, current_id)
    if is_log_channel(current):
        ctx.state["channel"] = current
        return StageCheck(OK, f"Log channel: {current.mention}")
    found = find_log_channel(ctx.guild)
    if found:
        ctx.state["channel"] = found
        return StageCheck(CHANGE, f"Use {found.mention} as the log channel")
    ctx.state["create"] = True
    return StageCheck(CHANGE, f"Create a private #{LOG_CHANNEL_NAME} (only staff and Dexel can see it)")


def _channel_perms(ctx: StageContext):
    if ctx.state.get("create"):
        return missing_guild_perms(ctx.guild, ("manage_channels",))
    return []


async def _apply_channel(ctx: StageContext) -> str:
    ch = ctx.state.get("channel")
    if ctx.state.get("create"):
        ch = await create_log_channel(ctx.guild)
        ctx.state["channel"] = ch
        ctx.state["create"] = False
    if ch is None:
        raise StageError("No log channel to use.")
    await ctx.db.update_module_config("autolog", ctx.guild.id, channel_id=ch.id)
    ctx.cfg["channel_id"] = ch.id
    return f"Log channel set to {ch.mention}"


async def _check_access(ctx: StageContext) -> StageCheck:
    if ctx.state.get("create"):
        return StageCheck(OK, "Dexel can post in the new channel")
    ch = ctx.state.get("channel")
    if not missing_channel_perms(ctx.guild, ch, POST_PERMS):
        return StageCheck(OK, f"Dexel can post in {ch.mention}")
    return StageCheck(CHANGE, f"Let Dexel post in {ch.mention}")


def _access_perms(ctx: StageContext):
    return missing_guild_perms(ctx.guild, ("manage_channels", "manage_roles"))


async def _apply_access(ctx: StageContext) -> str:
    ch = ctx.state.get("channel")
    await ensure_post_access(ch, ctx.guild.me)
    return f"Dexel can post in {ch.mention}"


async def _check_detectors(ctx: StageContext) -> StageCheck:
    off = [k for k in KEY_DETECTORS if not ctx.cfg.get(k, True)]
    on = sum(1 for k in DETECTORS if ctx.cfg.get(k, True))
    if not off:
        return StageCheck(OK, f"Key events are logged ({on} of {len(DETECTORS)} detectors on)")
    ctx.state["detectors_off"] = off
    return StageCheck(CHANGE, f"Turn on {len(off)} key detector{'s' if len(off) != 1 else ''} (bans, joins, deletes...)")


async def _apply_detectors(ctx: StageContext) -> str:
    off = ctx.state.get("detectors_off") or []
    if off:
        await ctx.db.update_module_config("autolog", ctx.guild.id, **{k: True for k in off})
        ctx.cfg.update({k: True for k in off})
    return f"Turned on {len(off)} detector{'s' if len(off) != 1 else ''}"


STAGE = TargetStage(items=(
    StageItem("channel", _check_channel, _apply_channel, _channel_perms),
    StageItem("access", _check_access, _apply_access, _access_perms),
    StageItem("detectors", _check_detectors, _apply_detectors),
    gate_item("autolog", "AutoLog"),
))

SPEC = ModuleSpec(
    key="autolog",
    title="AutoLog",
    table="autolog_config",
    setup_command="autolog",
    has_updated_at=True,
    # The AutoLog dispatcher's cache is cleared by ConfigCacheManager.invalidate_guild(..., "autolog").
    cog_names=(),
    fields=(
        Field("channel_id", "channel", "Log channel", keep_on_reset=True),
        *(Field(key, "bool", label, default=True) for _, _, items in CATEGORIES for key, label in items),
    ),
    is_ready=lambda cfg: bool(cfg.get("channel_id")),
    stage=STAGE,
)
