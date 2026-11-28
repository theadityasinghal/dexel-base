"""Starboard spec and its 1-click target stage."""

from __future__ import annotations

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

POST_PERMS = ("view_channel", "send_messages", "embed_links")
DEFAULT_CHANNEL_NAME = "starboard"


def _current_channel(ctx: StageContext):
    cid = ctx.cfg.get("channel_id")
    ch = ctx.guild.get_channel(int(cid)) if cid else None
    return ch if isinstance(ch, discord.TextChannel) else None


def _existing_named(guild: discord.Guild):
    for ch in guild.text_channels:
        if "starboard" in ch.name.lower():
            return ch
    return None


async def _check_channel(ctx: StageContext) -> StageCheck:
    preset = ctx.state.get("preset_channel")
    if preset is not None:
        if not isinstance(preset, discord.TextChannel):
            raise StageError("Pick a text channel for the starboard.")
        ctx.state["channel"] = preset
        if ctx.cfg.get("channel_id") == preset.id:
            return StageCheck(OK, f"Channel: {preset.mention}")
        return StageCheck(CHANGE, f"Use {preset.mention} as the starboard channel")
    ch = _current_channel(ctx)
    if ch:
        ctx.state["channel"] = ch
        return StageCheck(OK, f"Channel: {ch.mention}")
    found = _existing_named(ctx.guild)
    if found:
        ctx.state["channel"] = found
        return StageCheck(CHANGE, f"Use {found.mention} as the starboard channel")
    ctx.state["create"] = True
    return StageCheck(CHANGE, f"Create #{DEFAULT_CHANNEL_NAME} (members can react, only Dexel posts)")


def _channel_perms(ctx: StageContext):
    if ctx.state.get("create"):
        return missing_guild_perms(ctx.guild, ("manage_channels",))
    return missing_channel_perms(ctx.guild, ctx.state.get("channel"), POST_PERMS)


async def _apply_channel(ctx: StageContext) -> str:
    ch = ctx.state.get("channel")
    if ctx.state.get("create"):
        overwrites = {
            ctx.guild.default_role: discord.PermissionOverwrite(send_messages=False, add_reactions=True),
            ctx.guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True),
        }
        ch = await ctx.guild.create_text_channel(
            DEFAULT_CHANNEL_NAME, overwrites=overwrites, reason="Starboard 1-click setup"
        )
        ctx.state["channel"] = ch
    if ch is None:
        raise StageError("No starboard channel to use.")
    await ctx.db.update_module_config("starboard", ctx.guild.id, channel_id=ch.id)
    ctx.cfg["channel_id"] = ch.id
    return f"Starboard channel set to {ch.mention}"


async def _check_access(ctx: StageContext) -> StageCheck:
    if ctx.state.get("create"):
        return StageCheck(OK, "Dexel can post in the new channel")
    ch = ctx.state.get("channel")
    missing = missing_channel_perms(ctx.guild, ch, POST_PERMS)
    if not missing:
        return StageCheck(OK, f"Dexel can post in {ch.mention}" if ch else "Dexel can post")
    return StageCheck(CHANGE, f"Let Dexel post in {ch.mention}")


def _access_perms(ctx: StageContext):
    # Fixing a channel overwrite needs Manage Channels + Manage Roles at the server level.
    return missing_guild_perms(ctx.guild, ("manage_channels", "manage_roles"))


async def _apply_access(ctx: StageContext) -> str:
    from utils.channel_setup import ChannelSetupError, ensure_access

    ch = ctx.state.get("channel")
    try:
        await ensure_access(ch, ctx.guild.me, POST_PERMS, reason="Starboard 1-click setup")
    except ChannelSetupError as e:
        raise StageError(str(e))
    return f"Dexel can post in {ch.mention}"


STAGE = TargetStage(items=(
    StageItem("channel", _check_channel, _apply_channel, _channel_perms),
    StageItem("access", _check_access, _apply_access, _access_perms),
    gate_item("starboard", "Starboard"),
))

SPEC = ModuleSpec(
    key="starboard",
    title="Starboard",
    table="starboard_config",
    setup_command="starboard setup",
    cog_names=("starboard",),
    fields=(
        Field("channel_id", "channel", "Channel", keep_on_reset=True),
        Field("star_emoji", "emoji", "Star emoji", default="⭐", max_len=64),
        Field("threshold", "int", "Stars needed", default=3, min=1, max=25),
        Field("ignore_channels", "channels", "Ignored channels", default=[], max=10),
        Field("allow_self_star", "bool", "Self-stars count", default=True),
        Field("allow_bots", "bool", "Bot messages", default=False),
    ),
    is_ready=lambda cfg: bool(cfg.get("channel_id")),
    stage=STAGE,
)
