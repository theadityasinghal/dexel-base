"""Greetings spec and its 1-click target stage.

Message texts default to None (nothing stored): the listener then uses its built-in wording, so a
row saved before a text was ever edited keeps behaving the same.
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

POST_PERMS = ("view_channel", "send_messages", "attach_files")
DEFAULT_CHANNEL_NAME = "welcome"
SIDES = ("join", "leave", "dm")


def _text_fields(prefix: str):
    return (
        Field(f"{prefix}_text", "text", "Message text", max_len=2000, allow_empty=True),
        Field(f"{prefix}_title", "text", "Heading", max_len=256, allow_empty=True),
        Field(f"{prefix}_description", "text", "Text", max_len=3000, allow_empty=True),
        Field(f"{prefix}_footer", "text", "Small line", max_len=500, allow_empty=True),
        Field(f"{prefix}_card_enabled", "bool", "Picture", default=True),
    )


def _channel(guild: discord.Guild, cid):
    ch = guild.get_channel(int(cid)) if cid else None
    return ch if isinstance(ch, discord.TextChannel) else None


async def _check_channel(ctx: StageContext) -> StageCheck:
    preset = ctx.state.get("preset_channel")
    if preset is not None:
        if not isinstance(preset, discord.TextChannel):
            raise StageError("Pick a text or announcement channel for welcome messages.")
        ctx.state["channel"] = preset
        if ctx.cfg.get("join_channel_id") == preset.id:
            return StageCheck(OK, f"Welcome channel: {preset.mention}")
        return StageCheck(CHANGE, f"Welcome new members in {preset.mention}")
    ch = _channel(ctx.guild, ctx.cfg.get("join_channel_id"))
    if ch:
        ctx.state["channel"] = ch
        return StageCheck(OK, f"Welcome channel: {ch.mention}")
    system = getattr(ctx.guild, "system_channel", None)
    if isinstance(system, discord.TextChannel):
        ctx.state["channel"] = system
        return StageCheck(CHANGE, f"Welcome new members in {system.mention} (the server's system channel)")
    ctx.state["create"] = True
    return StageCheck(CHANGE, f"Create #{DEFAULT_CHANNEL_NAME} (only Dexel posts there)")


def _channel_perms(ctx: StageContext):
    if ctx.state.get("create"):
        return missing_guild_perms(ctx.guild, ("manage_channels",))
    return missing_channel_perms(ctx.guild, ctx.state.get("channel"), POST_PERMS)


async def _apply_channel(ctx: StageContext) -> str:
    ch = ctx.state.get("channel")
    if ctx.state.get("create"):
        overwrites = {
            ctx.guild.default_role: discord.PermissionOverwrite(send_messages=False),
            ctx.guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True,
                                                      attach_files=True),
        }
        ch = await ctx.guild.create_text_channel(
            DEFAULT_CHANNEL_NAME, overwrites=overwrites, reason="Greetings 1-click setup"
        )
        ctx.state["channel"] = ch
    if ch is None:
        raise StageError("No welcome channel to use.")
    await ctx.db.update_module_config("greetings", ctx.guild.id, join_channel_id=ch.id)
    ctx.cfg["join_channel_id"] = ch.id
    return f"Welcome channel set to {ch.mention}"


async def _check_access(ctx: StageContext) -> StageCheck:
    if ctx.state.get("create"):
        return StageCheck(OK, "Dexel can post in the new channel")
    ch = ctx.state.get("channel")
    missing = missing_channel_perms(ctx.guild, ch, POST_PERMS)
    if not missing:
        return StageCheck(OK, f"Dexel can post in {ch.mention}" if ch else "Dexel can post")
    return StageCheck(CHANGE, f"Let Dexel post in {ch.mention}")


def _access_perms(ctx: StageContext):
    return missing_guild_perms(ctx.guild, ("manage_channels", "manage_roles"))


async def _apply_access(ctx: StageContext) -> str:
    from utils.channel_setup import ChannelSetupError, ensure_access

    ch = ctx.state.get("channel")
    try:
        await ensure_access(ch, ctx.guild.me, POST_PERMS, reason="Greetings 1-click setup")
    except ChannelSetupError as e:
        raise StageError(str(e))
    return f"Dexel can post in {ch.mention}"


async def _check_join(ctx: StageContext) -> StageCheck:
    if ctx.cfg.get("join_enabled"):
        return StageCheck(OK, "Welcome messages are on")
    return StageCheck(CHANGE, "Turn welcome messages on")


async def _apply_join(ctx: StageContext) -> str:
    await ctx.db.update_module_config("greetings", ctx.guild.id, join_enabled=True)
    ctx.cfg["join_enabled"] = True
    return "Welcome messages are on"


STAGE = TargetStage(items=(
    StageItem("channel", _check_channel, _apply_channel, _channel_perms),
    StageItem("access", _check_access, _apply_access, _access_perms),
    StageItem("join", _check_join, _apply_join),
    gate_item("greetings", "Greetings"),
))

SPEC = ModuleSpec(
    key="greetings",
    title="Greetings",
    table="greetings_config",
    setup_command="greetings",
    has_updated_at=False,
    cog_names=("Greeting",),
    fields=(
        Field("join_channel_id", "channel", "Welcome channel", keep_on_reset=True),
        Field("join_enabled", "bool", "Welcome messages", default=False),
        *_text_fields("join"),
        Field("leave_channel_id", "channel", "Goodbye channel", keep_on_reset=True),
        Field("leave_enabled", "bool", "Goodbye messages", default=False),
        *_text_fields("leave"),
        Field("dm_enabled", "bool", "Welcome DM", default=False),
        *_text_fields("dm"),
        Field("auto_role_id", "role", "Auto role"),
    ),
    is_ready=lambda cfg: bool(cfg.get("join_channel_id") or cfg.get("leave_channel_id") or cfg.get("dm_enabled")),
    stage=STAGE,
)
