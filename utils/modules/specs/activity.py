"""Activity spec and its 1-click target stage.

Target: a rolling window inside 7 to 30 days, level-ups posted where Dexel can post (the configured
channel, or DMs when none is set), Dexel able to hand out every tier role (Manage Roles, role above
each tier), and the activity configGate on.

Role tiers, blacklists and multipliers live in their own tables (utils/db/mixins/activity.py).
"""

from __future__ import annotations

from typing import List

import discord

from utils.modules.spec import Field, ModuleSpec
from utils.modules.stage import (
    CHANGE,
    OK,
    PermNeed,
    StageCheck,
    StageContext,
    StageError,
    StageItem,
    TargetStage,
    gate_item,
    missing_channel_perms,
    missing_guild_perms,
)

DEFAULT_ROLE_GAIN_MESSAGE = "{user} reached the **{role}** activity tier in **{server}** with **{points}** points!"
DEFAULT_WINDOW_DAYS = 7
MIN_WINDOW_DAYS, MAX_WINDOW_DAYS = 7, 30
# Level-up posts are a message plus the level-up card image.
LEVELUP_PERMS = ("view_channel", "send_messages", "attach_files")
REASON = "Activity 1-click setup"


def tier_role_problems(guild: discord.Guild, role_ids) -> List[str]:
    """Tier roles Dexel can't hand out because they sit at or above its top role."""
    me = guild.me
    top = getattr(me, "top_role", None)
    if top is None:
        return []
    out = []
    for rid in role_ids:
        role = guild.get_role(int(rid))
        if role is not None and role >= top:
            out.append(role.mention)
    return out


def _tier_ids(ctx: StageContext):
    from utils.activity_cache import activity_cache

    return list(activity_cache.role_tiers.get(ctx.guild.id, {}).keys())


# --- window ---

async def _check_window(ctx: StageContext) -> StageCheck:
    days = ctx.cfg.get("activity_window_days") or DEFAULT_WINDOW_DAYS
    if MIN_WINDOW_DAYS <= int(days) <= MAX_WINDOW_DAYS:
        return StageCheck(OK, f"Rolling window: {days} days")
    return StageCheck(CHANGE, f"Set the rolling window to {DEFAULT_WINDOW_DAYS} days")


async def _apply_window(ctx: StageContext) -> str:
    await ctx.db.update_module_config("activity", ctx.guild.id, activity_window_days=DEFAULT_WINDOW_DAYS)
    ctx.cfg["activity_window_days"] = DEFAULT_WINDOW_DAYS
    return f"Rolling window set to {DEFAULT_WINDOW_DAYS} days"


# --- level-up channel ---

def _places(cfg) -> str:
    places = []
    if cfg.get("notify_dm"):
        places.append("DMs")
    if cfg.get("notify_current_channel"):
        places.append("the channel the member was active in")
    return " and ".join(places) if places else "nowhere (only the role is given)"


async def _check_announce(ctx: StageContext) -> StageCheck:
    preset = ctx.state.get("preset_channel")
    current_id = ctx.cfg.get("dedicated_channel_id")
    if preset is not None:
        if not isinstance(preset, discord.TextChannel):
            raise StageError("Pick a text channel for level-up posts.")
        ctx.state["channel"] = preset
        if current_id != preset.id or not ctx.cfg.get("notify_dedicated_channel"):
            ctx.state["set_channel"] = True
            return StageCheck(CHANGE, f"Post level-ups in {preset.mention}")
    elif current_id and ctx.cfg.get("notify_dedicated_channel"):
        ch = ctx.guild.get_channel(int(current_id))
        if not isinstance(ch, discord.TextChannel):
            ctx.state["clear_channel"] = True
            return StageCheck(CHANGE, "Stop posting level-ups in a channel that no longer exists")
        ctx.state["channel"] = ch
    else:
        # No channel is needed: level-ups still reach DMs or the member's own channel.
        return StageCheck(OK, f"Level-ups go to {_places(ctx.cfg)}")
    ch = ctx.state["channel"]
    if missing_channel_perms(ctx.guild, ch, LEVELUP_PERMS):
        ctx.state["fix_access"] = True
        return StageCheck(CHANGE, f"Let Dexel post level-ups in {ch.mention}")
    return StageCheck(OK, f"Level-ups post in {ch.mention}")


def _announce_perms(ctx: StageContext) -> List[PermNeed]:
    if ctx.state.get("set_channel"):
        return missing_channel_perms(ctx.guild, ctx.state.get("channel"), LEVELUP_PERMS)
    if ctx.state.get("fix_access"):
        # Fixing a channel overwrite needs Manage Channels + Manage Roles at the server level.
        return missing_guild_perms(ctx.guild, ("manage_channels", "manage_roles"))
    return []


async def _apply_announce(ctx: StageContext) -> str:
    if ctx.state.get("clear_channel"):
        await ctx.db.update_module_config("activity", ctx.guild.id, dedicated_channel_id=None,
                                          notify_dedicated_channel=False)
        ctx.cfg.update(dedicated_channel_id=None, notify_dedicated_channel=False)
        return "Level-up channel cleared (it was deleted)"
    ch = ctx.state.get("channel")
    if ch is None:
        raise StageError("No level-up channel to use.")
    if ctx.state.get("fix_access"):
        from utils.channel_setup import ChannelSetupError, ensure_access

        try:
            await ensure_access(ch, ctx.guild.me, LEVELUP_PERMS, reason=REASON)
        except ChannelSetupError as e:
            raise StageError(str(e))
        return f"Dexel can post level-ups in {ch.mention}"
    await ctx.db.update_module_config("activity", ctx.guild.id, dedicated_channel_id=ch.id,
                                      notify_dedicated_channel=True)
    ctx.cfg.update(dedicated_channel_id=ch.id, notify_dedicated_channel=True)
    return f"Level-ups post in {ch.mention}"


# --- tier roles ---

async def _check_roles(ctx: StageContext) -> StageCheck:
    tiers = _tier_ids(ctx)
    if not tiers:
        return StageCheck(OK, "No reward roles yet (add them under Roles)")
    have = ctx.guild.me.guild_permissions if ctx.guild.me else discord.Permissions.none()
    if not have.manage_roles:
        return StageCheck(CHANGE, f"Let Dexel give the {len(tiers)} reward role{'s' if len(tiers) != 1 else ''}")
    above = tier_role_problems(ctx.guild, tiers)
    if above:
        raise StageError(f"Move Dexel's role above {', '.join(above)} in Server Settings > Roles, "
                         "so it can give those reward roles.")
    return StageCheck(OK, f"Dexel can give the {len(tiers)} reward role{'s' if len(tiers) != 1 else ''}")


def _roles_perms(ctx: StageContext) -> List[PermNeed]:
    return missing_guild_perms(ctx.guild, ("manage_roles",))


async def _apply_roles(ctx: StageContext) -> str:
    # Only reached once Dexel has Manage Roles (the plan is blocked until then).
    return "Dexel can give the reward roles"


STAGE = TargetStage(items=(
    StageItem("window", _check_window, _apply_window),
    StageItem("announce", _check_announce, _apply_announce, _announce_perms),
    StageItem("roles", _check_roles, _apply_roles, _roles_perms),
    gate_item("activity", "Activity"),
))

SPEC = ModuleSpec(
    key="activity",
    title="Activity",
    table="guild_activity_settings",
    setup_command="activity setup",
    has_updated_at=False,
    gate_needs_ready=False,
    cog_names=("activity",),
    fields=(
        Field("activity_window_days", "int", "Rolling window (days)", default=DEFAULT_WINDOW_DAYS,
              min=MIN_WINDOW_DAYS, max=MAX_WINDOW_DAYS, help="7 to 30 days"),
        Field("remove_old_roles", "bool", "Remove lower reward roles", default=False),
        Field("notify_dm", "bool", "Level-up DMs", default=True),
        Field("notify_dedicated_channel", "bool", "Level-up channel posts", default=False),
        Field("notify_current_channel", "bool", "Posts where the member was active", default=False),
        Field("dedicated_channel_id", "channel", "Level-up channel", keep_on_reset=True),
        Field("role_gain_message", "text", "Level-up message", default=DEFAULT_ROLE_GAIN_MESSAGE, max_len=1000,
              help="{user}, {role}, {server}, {points}, {window}"),
    ),
    # Tracking needs no channel or role: it works as soon as it is on.
    is_ready=lambda cfg: True,
    stage=STAGE,
)
