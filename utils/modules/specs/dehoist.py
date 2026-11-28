"""Dehoist spec and its 1-click target stage.

Target: Dexel has Manage Nicknames (blocking: Dexel can't grant it to itself) and the Dehoist
configGate is on, so hoisted names are cleaned when members join or rename.
"""

from __future__ import annotations

from utils.modules.spec import Field, ModuleSpec
from utils.modules.stage import (
    CHANGE,
    OK,
    StageCheck,
    StageContext,
    StageItem,
    TargetStage,
    gate_item,
    missing_guild_perms,
)

MODES = (("strip", "Remove the symbols"), ("replace", "Use the fallback name"))


async def _check_rename(ctx: StageContext) -> StageCheck:
    if not missing_guild_perms(ctx.guild, ("manage_nicknames",)):
        return StageCheck(OK, "Dexel can rename members")
    return StageCheck(CHANGE, "Let Dexel rename members")


def _rename_perms(ctx: StageContext):
    return missing_guild_perms(ctx.guild, ("manage_nicknames",))


async def _apply_rename(ctx: StageContext) -> str:
    # Only reached once the permission is there (the plan is rebuilt before Apply).
    return "Dexel can rename members"


STAGE = TargetStage(items=(
    StageItem("rename", _check_rename, _apply_rename, _rename_perms),
    gate_item("dehoist", "Dehoist"),
))

SPEC = ModuleSpec(
    key="dehoist",
    title="Dehoist",
    table="dehoist_config",
    setup_command="dehoist",
    has_updated_at=True,
    cog_names=("Dehoist",),
    fields=(
        Field("action_mode", "choice", "Mode", default="strip", choices=MODES),
        Field("fallback_name", "text", "Fallback name", default="Dehoisted {username}", max_len=64,
              help="{username} is the member's username"),
        Field("custom_hoist_chars", "text", "Extra symbols", default="", max_len=100, allow_empty=True,
              help="Extra characters that count as hoisting, e.g. ⚡👑"),
        Field("exempt_roles", "roles", "Exempt roles", default=[], max=10),
        Field("ignore_bots", "bool", "Ignore bots", default=True),
        Field("log_actions", "bool", "Log renames", default=True),
    ),
    stage=STAGE,
)
