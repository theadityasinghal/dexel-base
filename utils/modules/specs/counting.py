"""Counting spec and its 1-click target stage.

The ``counting`` table also holds the game state (count, last counter, high score). Only the channel is
config; the game state stays on the ServerMixin game methods (``get_counting_state``, ``reset_count``...).
"""

from __future__ import annotations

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

# Reacting needs Read Message History as well as Add Reactions.
COUNT_PERMS = ("view_channel", "send_messages", "add_reactions", "read_message_history")
DEFAULT_CHANNEL_NAME = "counting"


def _current_channel(ctx: StageContext):
    cid = ctx.cfg.get("channel_id")
    ch = ctx.guild.get_channel(int(cid)) if cid else None
    return ch if isinstance(ch, discord.TextChannel) else None


def _existing_named(guild: discord.Guild):
    for ch in guild.text_channels:
        if "counting" in ch.name.lower():
            return ch
    return None


async def _check_channel(ctx: StageContext) -> StageCheck:
    preset = ctx.state.get("preset_channel")
    if preset is not None:
        if not isinstance(preset, discord.TextChannel):
            raise StageError("Pick a text channel for counting.")
        ctx.state["channel"] = preset
        if ctx.cfg.get("channel_id") == preset.id:
            return StageCheck(OK, f"Channel: {preset.mention}")
        return StageCheck(CHANGE, f"Count in {preset.mention}")
    ch = _current_channel(ctx)
    if ch:
        ctx.state["channel"] = ch
        return StageCheck(OK, f"Channel: {ch.mention}")
    found = _existing_named(ctx.guild)
    if found:
        ctx.state["channel"] = found
        return StageCheck(CHANGE, f"Count in {found.mention}")
    ctx.state["create"] = True
    return StageCheck(CHANGE, f"Create #{DEFAULT_CHANNEL_NAME}")


def _channel_perms(ctx: StageContext):
    if ctx.state.get("create"):
        return missing_guild_perms(ctx.guild, ("manage_channels",))
    return missing_channel_perms(ctx.guild, ctx.state.get("channel"), COUNT_PERMS)


async def _apply_channel(ctx: StageContext) -> str:
    ch = ctx.state.get("channel")
    if ctx.state.get("create"):
        overwrites = {
            ctx.guild.me: discord.PermissionOverwrite(**{p: True for p in COUNT_PERMS}),
        }
        ch = await ctx.guild.create_text_channel(
            DEFAULT_CHANNEL_NAME, overwrites=overwrites, reason="Counting 1-click setup"
        )
        ctx.state["channel"] = ch
    if ch is None:
        raise StageError("No counting channel to use.")
    await ctx.db.update_module_config("counting", ctx.guild.id, channel_id=ch.id)
    ctx.cfg["channel_id"] = ch.id
    return f"Counting channel set to {ch.mention}"


async def _check_access(ctx: StageContext) -> StageCheck:
    if ctx.state.get("create"):
        return StageCheck(OK, "Dexel can react in the new channel")
    ch = ctx.state.get("channel")
    missing = missing_channel_perms(ctx.guild, ch, COUNT_PERMS)
    if not missing:
        return StageCheck(OK, f"Dexel can read, post and react in {ch.mention}" if ch else "Dexel can react")
    return StageCheck(CHANGE, f"Let Dexel read, post and react in {ch.mention}")


def _access_perms(ctx: StageContext):
    return missing_guild_perms(ctx.guild, ("manage_channels", "manage_roles"))


async def _apply_access(ctx: StageContext) -> str:
    from utils.channel_setup import ChannelSetupError, ensure_access

    ch = ctx.state.get("channel")
    try:
        await ensure_access(ch, ctx.guild.me, COUNT_PERMS, reason="Counting 1-click setup")
    except ChannelSetupError as e:
        raise StageError(str(e))
    return f"Dexel can react in {ch.mention}"


STAGE = TargetStage(items=(
    StageItem("channel", _check_channel, _apply_channel, _channel_perms),
    StageItem("access", _check_access, _apply_access, _access_perms),
    gate_item("counting", "Counting"),
))

SPEC = ModuleSpec(
    key="counting",
    title="Counting",
    table="counting",
    setup_command="counting setup",
    cog_names=("counting",),
    fields=(
        Field("channel_id", "channel", "Channel", keep_on_reset=True),
    ),
    is_ready=lambda cfg: bool(cfg.get("channel_id")),
    stage=STAGE,
)
