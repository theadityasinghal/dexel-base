"""1-click setup: compare a guild to a module's target stage and reach it.

A ``TargetStage`` is an ordered list of ``StageItem``s. ``build_plan`` runs every item's ``check``
(read only, no API writes) and gathers the bot permissions the plan needs; the preview card shows
the result. ``apply_plan`` runs ``apply`` for the items that need a change, in order, and stops at the
first failure. The last item of every stage turns the module's configGate on (``gate_item``).

No LLM is involved: every line on the preview comes from these checks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import discord

OK = "ok"
CHANGE = "change"


class StageError(Exception):
    """An apply step that failed; the message is shown to the member as-is."""


@dataclass
class StageContext:
    bot: Any
    guild: discord.Guild
    db: Any
    cfg: Dict[str, Any]
    module: str
    # Items stash what check() decided (e.g. the channel to create) for apply() and later items.
    state: Dict[str, Any] = field(default_factory=dict)


@dataclass
class StageCheck:
    status: str          # OK or CHANGE
    text: str            # "Channel: #starboard" (ok) or "Create #starboard" (change)


@dataclass(frozen=True)
class PermNeed:
    perm: str            # discord.Permissions attribute name
    where: str           # "the server" or "#channel"
    blocking: bool = True

    @property
    def label(self) -> str:
        from utils.channel_setup import perm_label

        return perm_label(self.perm)


@dataclass
class StageItem:
    key: str
    check: Callable[[StageContext], Awaitable[StageCheck]]
    apply: Callable[[StageContext], Awaitable[str]]
    perms: Optional[Callable[[StageContext], List[PermNeed]]] = None


@dataclass
class TargetStage:
    items: Sequence[StageItem]


@dataclass
class PlanLine:
    item: StageItem
    check: StageCheck


@dataclass
class StagePlan:
    lines: List[PlanLine]
    missing: List[PermNeed]
    errors: List[str] = field(default_factory=list)   # checks that can't proceed (shown, block Apply)

    @property
    def changes(self) -> List[PlanLine]:
        return [l for l in self.lines if l.check.status == CHANGE]

    @property
    def correct(self) -> List[PlanLine]:
        return [l for l in self.lines if l.check.status == OK]

    @property
    def blocked(self) -> bool:
        return bool(self.errors) or any(p.blocking for p in self.missing)


def missing_guild_perms(guild: discord.Guild, perms: Sequence[str]) -> List[PermNeed]:
    have = guild.me.guild_permissions if guild.me else discord.Permissions.none()
    return [PermNeed(p, "the server") for p in perms if not getattr(have, p, False)]


def missing_channel_perms(guild: discord.Guild, channel: Any, perms: Sequence[str]) -> List[PermNeed]:
    if channel is None or guild.me is None:
        return []
    have = channel.permissions_for(guild.me)
    return [PermNeed(p, f"#{channel.name}") for p in perms if not getattr(have, p, False)]


def gate_item(module: str, title: str) -> StageItem:
    """Final item of every stage: the module's configGate on."""

    async def check(ctx: StageContext) -> StageCheck:
        if ctx.cfg.get("enabled"):
            return StageCheck(OK, f"{title} is on")
        return StageCheck(CHANGE, f"Turn {title} on")

    async def apply(ctx: StageContext) -> str:
        from utils.gates import set_config_gate

        await set_config_gate(ctx.bot, ctx.guild.id, **{module: True})
        ctx.cfg["enabled"] = True
        return f"Turned {title} on"

    return StageItem("gate", check, apply)


async def build_plan(stage: TargetStage, ctx: StageContext) -> StagePlan:
    lines: List[PlanLine] = []
    missing: List[PermNeed] = []
    errors: List[str] = []
    for item in stage.items:
        try:
            result = await item.check(ctx)
        except StageError as e:
            errors.append(str(e))
            break
        lines.append(PlanLine(item, result))
        if result.status == CHANGE and item.perms:
            for need in item.perms(ctx):
                if need not in missing:
                    missing.append(need)
    return StagePlan(lines, missing, errors)


async def apply_plan(plan: StagePlan, ctx: StageContext) -> List[Tuple[PlanLine, bool, str]]:
    """Runs each change in order; stops at the first failure. Returns (line, ok, text) per attempted item."""
    results: List[Tuple[PlanLine, bool, str]] = []
    for line in plan.changes:
        try:
            text = await line.item.apply(ctx)
            results.append((line, True, text))
        except StageError as e:
            results.append((line, False, str(e)))
            break
        except discord.Forbidden:
            results.append((line, False, "Dexel is missing a permission for this step."))
            break
        except discord.HTTPException as e:
            results.append((line, False, f"Discord refused this step ({e.status})."))
            break
    return results
