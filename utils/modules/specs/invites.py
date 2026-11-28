"""Invite tracking spec and its 1-click target stage.

Target: Dexel has Manage Server (Discord only shows invite uses to it) and the invites configGate is on.
Fake-account age and rejoin rules keep their defaults unless the caller passes values.
"""

from __future__ import annotations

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
    missing_guild_perms,
)


def can_read_invites(guild) -> bool:
    me = getattr(guild, "me", None)
    return bool(me and me.guild_permissions.manage_guild)


async def _check_access(ctx: StageContext) -> StageCheck:
    if can_read_invites(ctx.guild):
        return StageCheck(OK, "Dexel can see invites (Manage Server)")
    return StageCheck(CHANGE, "Give Dexel Manage Server so it can see which invite each member used")


def _access_perms(ctx: StageContext):
    return missing_guild_perms(ctx.guild, ("manage_guild",))


async def _apply_access(ctx: StageContext) -> str:
    # Only reached when the permission is there now (the plan is blocked otherwise).
    if not can_read_invites(ctx.guild):
        raise StageError("Dexel still needs Manage Server to see invites.")
    return "Dexel can see invites"


STAGE = TargetStage(items=(
    StageItem("access", _check_access, _apply_access, _access_perms),
    gate_item("invites", "Invite tracking"),
))

SPEC = ModuleSpec(
    key="invites",
    title="Invites",
    table="invite_config",
    setup_command="invites setup",
    cog_names=("invites",),
    fields=(
        Field("fake_threshold_days", "int", "Fake account age", default=3, min=0, max=365,
              help="Days. Younger accounts count as fake (0 turns it off)"),
        Field("dont_count_rejoins", "bool", "Rejoins count as fake", default=True),
    ),
    stage=STAGE,
)
