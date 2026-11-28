"""
Single write path for Dexel's gates.

Every configGate / commandGate change from a cog, dashboard view or REST handler goes
through these helpers so the database write and the in-memory cache invalidation can
never drift apart.
"""

import logging
from typing import Any, Dict, Optional

from discord.ext import commands

logger = logging.getLogger("dexel.gates")


def _get_db(bot: commands.Bot) -> Optional[Any]:
    db = getattr(bot, "db_manager", None)
    if not db and getattr(bot, "db_pool", None):
        from utils.db import DatabaseManager
        db = DatabaseManager(bot.db_pool)
    return db


def _invalidate(bot: commands.Bot, guild_id: int, modules: Optional[list] = None) -> None:
    """Drop gate caches plus the config caches of the touched modules (their getters expose 'enabled')."""
    from utils.config_cache import ConfigCacheManager

    registry = getattr(bot, "guild_registry", None)
    if registry is not None:
        registry.invalidate(guild_id)
    else:
        from utils.command_gate import CommandGate
        CommandGate.invalidate(guild_id)
    for module in modules or ["rules"]:
        ConfigCacheManager.invalidate_guild(bot, guild_id, module)


async def set_config_gate(bot: commands.Bot, guild_id: int, **gates: bool) -> Dict[str, bool]:
    """Persist configGate states and invalidate every cache that mirrors them."""
    db = _get_db(bot)
    if db is None:
        raise RuntimeError("Database service unavailable")
    result = await db.update_guild_config_gate(guild_id, **gates)
    _invalidate(bot, guild_id, list(gates))
    logger.info(f"configGate updated for guild {guild_id}: {gates}")
    return result


async def set_module_commands_enabled(bot: commands.Bot, guild_id: int, module: str, enabled: bool) -> Dict[str, Any]:
    """Flip a module's commandGate (channel restrictions are preserved)."""
    db = _get_db(bot)
    if db is None:
        raise RuntimeError("Database service unavailable")
    result = await db.set_module_command_enabled(guild_id, module, enabled)
    _invalidate(bot, guild_id)
    logger.info(f"commandGate for module '{module}' set to {enabled} in guild {guild_id}")
    return result


async def update_command_rules(
    bot: commands.Bot,
    guild_id: int,
    modules: Optional[Dict[str, Any]] = None,
    commands_rules: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge command/module rules (None values delete a rule) and invalidate caches."""
    db = _get_db(bot)
    if db is None:
        raise RuntimeError("Database service unavailable")
    result = await db.update_guild_command_rules(guild_id, modules=modules, commands=commands_rules)
    _invalidate(bot, guild_id)
    logger.info(f"Command rules updated for guild {guild_id}")
    return result
