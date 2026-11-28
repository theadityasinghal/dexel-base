"""First-time setup of a module, as one service per module.

Each function saves the few settings a module needs to work and turns its configGate on through
``utils.gates.set_config_gate`` (the only place that also invalidates the registry and caches). The
setup wizards call them when the member presses "Turn on", and the AI's ``setup`` module actions call
the same functions, so both paths behave the same and neither writes a gate behind ``utils.gates``' back.

Every function returns ``(ok, message)``. ``strict`` refuses when Dexel lacks the permissions it needs
in the chosen channel; the wizards pass ``strict=False`` because they already warned on selection.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import discord

Result = Tuple[bool, str]


def _db(bot: Any) -> Any:
    db = getattr(bot, "db_manager", None)
    if db is None and getattr(bot, "db_pool", None) is not None:
        from utils.db import DatabaseManager

        db = DatabaseManager(bot.db_pool)
    return db


def _missing(guild: discord.Guild, channel: Any, perms: Tuple[str, ...]) -> List[str]:
    me = guild.me
    if channel is None or me is None or not hasattr(channel, "permissions_for"):
        return []
    have = channel.permissions_for(me)
    return [p.replace("_", " ").title() for p in perms if not getattr(have, p, False)]


def _refuse_missing(guild: discord.Guild, channel: Any, perms: Tuple[str, ...]) -> Optional[str]:
    missing = _missing(guild, channel, perms)
    if missing:
        return f"Dexel needs {', '.join(missing)} in #{getattr(channel, 'name', 'that channel')}."
    return None


async def _turn_on(bot: Any, guild: discord.Guild, module: str, cog_names: Tuple[str, ...] = ()) -> None:
    from utils.config_cache import ConfigCacheManager
    from utils.gates import set_config_gate

    await set_config_gate(bot, guild.id, **{module: True})
    for name in cog_names:
        cog = bot.get_cog(name)
        if cog is not None and hasattr(cog, "invalidate_config_cache"):
            cog.invalidate_config_cache(guild.id)
    ConfigCacheManager.invalidate_guild(bot, guild.id, module)


async def reach_target_stage(
    bot: Any,
    guild: discord.Guild,
    module: str,
    channel: Any = None,
    values: Optional[Dict[str, Any]] = None,
    report: Optional[Dict[str, Any]] = None,
    presets: Optional[Dict[str, Any]] = None,
) -> Result:
    """1-click setup: bring a module to its spec's target stage (utils/modules/stage.py).

    `channel` presets the module's main channel (the AI passes the one the member named), `values`
    saves fields first. `presets` adds more picks the stage reads as ``ctx.state["preset_<key>"]``
    (e.g. tickets' staff_role, log_channel). `report` (a dict) receives the "plan" and per-item "results" for the preview card.
    The 1-click preview's Apply button and the AI's `setup` action both run this.
    """
    from utils.modules import FieldError, get_spec
    from utils.modules.stage import StageContext, apply_plan, build_plan

    db = _db(bot)
    if db is None:
        return False, "The database is unavailable right now. Try again in a moment."
    spec = get_spec(module)
    if spec.stage is None:
        return False, f"1-click setup isn't available for {spec.title} yet."
    if values:
        try:
            await db.update_module_config(module, guild.id, **values)
        except FieldError as e:
            return False, str(e)
    cfg = await db.get_module_config(module, guild.id)
    ctx = StageContext(bot, guild, db, cfg, module, state={"preset_channel": channel} if channel is not None else {})
    ctx.state.update({f"preset_{k}": v for k, v in (presets or {}).items() if v is not None})
    plan = await build_plan(spec.stage, ctx)
    if report is not None:
        report["plan"] = plan
    if plan.errors:
        return False, plan.errors[0]
    if plan.blocked:
        needs = ", ".join(f"{p.label} in {p.where}" for p in plan.missing if p.blocking)
        return False, f"Dexel needs {needs} first."
    if not plan.changes:
        return True, f"{spec.title} is already set up."
    results = await apply_plan(plan, ctx)
    if report is not None:
        report["results"] = results
    from utils.config_cache import ConfigCacheManager

    for name in spec.cog_names:
        cog = bot.get_cog(name)
        if cog is not None and hasattr(cog, "invalidate_config_cache"):
            cog.invalidate_config_cache(guild.id)
    ConfigCacheManager.invalidate_guild(bot, guild.id, module)
    if all(ok for _, ok, _ in results):
        return True, f"{spec.title} is set up: " + "; ".join(text for _, _, text in results) + "."
    return False, f"1-click setup stopped: {results[-1][2]}"
