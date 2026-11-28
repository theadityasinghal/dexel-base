"""
Guild State & Config Gate Registry for Dexel.

Provides a unified, in-memory, high-performance registry for per-guild
Config Gate statuses (is a background feature active in this server?), plus the
single cache-invalidation entry point shared with CommandGate.
"""

from dataclasses import dataclass, field
import asyncio
import logging
import time
from typing import Dict, Optional

from discord.ext import commands

logger = logging.getLogger("dexel.guild_registry")


@dataclass(slots=True)
class GuildState:
    """In-memory representation of a guild's configGate states."""
    guild_id: int
    config_gate: Dict[str, bool] = field(default_factory=dict)
    cached_at: float = 0.0

    def is_config_active(self, module_name: str) -> bool:
        """Sub-microsecond check: is this background feature active in this server?

        A catalogued module without a configGate (moderation, music, ai...) is always active."""
        from utils.command_gate import CONFIG_GATE_DEFAULTS, MODULE_CATALOG

        mod_lower = module_name.lower()
        info = MODULE_CATALOG.get(mod_lower)
        if info is not None and not info.get("has_config_gate"):
            return True
        return bool(self.config_gate.get(mod_lower, CONFIG_GATE_DEFAULTS.get(mod_lower, False)))


class GuildRegistry:
    """
    Centralized registry managing in-memory GuildState with TTL caching and unified invalidation.
    On a database error the last known state is kept (stale-on-error) instead of caching
    an empty state that would read every feature as off.
    """

    ERROR_RETRY_SECONDS: float = 5.0

    def __init__(self, bot: commands.Bot, ttl: float = 300.0) -> None:
        self.bot = bot
        self._ttl = ttl
        self._cache: Dict[int, GuildState] = {}
        # Fixed pool of 64 locks to prevent unbounded memory growth under multi-guild load
        self._locks = [asyncio.Lock() for _ in range(64)]
        # Bumped by invalidate(): a read that started before a write must not cache the old state after it.
        self._generation = 0

    def _get_lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks[guild_id % 64]

    def invalidate(self, guild_id: Optional[int] = None) -> None:
        """
        Single gate-cache invalidation entry point: drops GuildRegistry and CommandGate state.
        Module config caches are handled by ConfigCacheManager, which calls into this.
        """
        from utils.command_gate import CommandGate

        self._generation += 1
        if guild_id is not None:
            self._cache.pop(guild_id, None)
        else:
            self._cache.clear()
        CommandGate.invalidate(guild_id)

    def evict(self, guild_id: int) -> None:
        """Forget a guild entirely (e.g. after the bot leaves it)."""
        self.invalidate(guild_id)

    async def get(self, guild_id: int) -> GuildState:
        """Fetch GuildState from RAM cache, querying PostgreSQL if absent or expired."""
        now = time.monotonic()
        entry = self._cache.get(guild_id)
        if entry and (now - entry.cached_at) < self._ttl:
            return entry

        async with self._get_lock(guild_id):
            now = time.monotonic()
            entry = self._cache.get(guild_id)
            if entry and (now - entry.cached_at) < self._ttl:
                return entry

            db = getattr(self.bot, "db_manager", None)
            if not db and getattr(self.bot, "db_pool", None):
                from utils.db import DatabaseManager
                db = DatabaseManager(self.bot.db_pool)

            generation = self._generation
            try:
                if db is None:
                    raise RuntimeError("database unavailable")
                config_gate = await db.get_guild_config_gate_status(guild_id)
            except Exception as e:
                logger.warning(f"Error fetching config gates for guild {guild_id}: {e}")
                # Retry soon; until then serve the last known state, or catalog defaults if none
                retry_at = now - self._ttl + self.ERROR_RETRY_SECONDS
                state = GuildState(
                    guild_id=guild_id,
                    config_gate=entry.config_gate if entry else {},
                    cached_at=retry_at,
                )
                self._cache[guild_id] = state
                return state

            state = GuildState(guild_id=guild_id, config_gate=config_gate, cached_at=now)
            if generation == self._generation:
                self._cache[guild_id] = state
            return state

    async def is_config_active(self, guild_id: Optional[int], module_name: str) -> bool:
        """Helper to quickly check if a module's Config Gate is active."""
        if not guild_id:
            return False
        state = await self.get(guild_id)
        return state.is_config_active(module_name)

    async def warm(self) -> None:
        """Bulk-load every stored configGate row into the cache."""
        db = getattr(self.bot, "db_manager", None)
        if db is None:
            return
        from utils.command_gate import CONFIG_GATE_DEFAULTS

        now = time.monotonic()
        for r in await db.get_all_guild_config_gates():
            gates = r["gates"]
            self._cache[r["guild_id"]] = GuildState(
                guild_id=r["guild_id"],
                config_gate={k: bool(gates.get(k, d)) for k, d in CONFIG_GATE_DEFAULTS.items()},
                cached_at=now,
            )
