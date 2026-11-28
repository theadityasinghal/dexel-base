import logging
import time
from typing import Any, Dict, Optional, Set, Tuple

logger = logging.getLogger("dexel.cache")


class ConfigCacheManager:
    """
    Centralized cache manager for Dexel's config caches.
    Ensures that configuration updates via Discord slash commands immediately
    invalidate API caches, and vice versa.
    """

    # In-memory API Guild Config Cache: guild_id -> (payload, expires_at)
    _guild_config_cache: Dict[int, Tuple[Dict[str, Any], float]] = {}
    GUILD_CONFIG_CACHE_TTL: float = 300.0  # 5 minutes

    # Re-entrancy guard to prevent recursive invalidation loops
    _active_invalidations: Set[Tuple[int, Optional[str]]] = set()

    @classmethod
    def get_cached_guild_config(cls, guild_id: int) -> Optional[Dict[str, Any]]:
        """Retrieves cached monolithic guild config if present and not expired."""
        entry = cls._guild_config_cache.get(guild_id)
        if entry:
            payload, expires_at = entry
            if time.time() < expires_at:
                return payload
            cls._guild_config_cache.pop(guild_id, None)
        return None

    @classmethod
    def set_cached_guild_config(cls, guild_id: int, payload: Dict[str, Any]) -> None:
        """Caches the monolithic guild config for GUILD_CONFIG_CACHE_TTL seconds."""
        cls._guild_config_cache[guild_id] = (payload, time.time() + cls.GUILD_CONFIG_CACHE_TTL)

    @classmethod
    def clear_api_cache(cls, guild_id: Optional[int] = None) -> None:
        """Clears the API config cache for a specific guild, or all if guild_id is None."""
        if guild_id is not None:
            cls._guild_config_cache.pop(guild_id, None)
        else:
            cls._guild_config_cache.clear()

    @classmethod
    def invalidate_guild(
        cls,
        bot: Optional[Any],
        guild_id: Optional[int],
        module: Optional[str] = None,
    ) -> None:
        """
        Invalidates the API cache and notifies corresponding bot cogs.
        Safe against recursive calls. guild_id=None clears the API cache and gate caches globally.
        """
        if guild_id is None:
            cls.clear_api_cache()
            if bot is not None and getattr(bot, "guild_registry", None):
                bot.guild_registry.invalidate(None)
            return

        key = (guild_id, module)
        if key in cls._active_invalidations:
            return

        cls._active_invalidations.add(key)
        try:
            # 1. Invalidate the guild config cache
            cls._guild_config_cache.pop(guild_id, None)

            # 2. Invalidate Bot Cogs if bot instance is accessible
            if bot is not None:
                mod_lower = module.lower() if module else None

                # Starboard
                if mod_lower in (None, "starboard"):
                    sb_cog = bot.get_cog("starboard") or bot.get_cog("Starboard")
                    if sb_cog and hasattr(sb_cog, "invalidate_config_cache"):
                        sb_cog.invalidate_config_cache(guild_id)

                # Greetings
                if mod_lower in (None, "greetings", "greeting"):
                    gr_cog = bot.get_cog("Greeting")
                    if gr_cog and hasattr(gr_cog, "invalidate_config_cache"):
                        gr_cog.invalidate_config_cache(guild_id)

                # Activity
                if mod_lower in (None, "activity"):
                    act_cog = bot.get_cog("activity") or bot.get_cog("Activity")
                    if act_cog and hasattr(act_cog, "invalidate_config_cache"):
                        act_cog.invalidate_config_cache(guild_id)

                # Dehoist
                if mod_lower in (None, "dehoist"):
                    dh_cog = bot.get_cog("dehoist") or bot.get_cog("Dehoist")
                    if dh_cog and hasattr(dh_cog, "invalidate_config_cache"):
                        dh_cog.invalidate_config_cache(guild_id)

                # Music
                if mod_lower in (None, "music"):
                    ms_cog = bot.get_cog("music") or bot.get_cog("Music")
                    if ms_cog and hasattr(ms_cog, "invalidate_config_cache"):
                        ms_cog.invalidate_config_cache(guild_id)

                # AI
                if mod_lower in (None, "ai"):
                    ai_cog = bot.get_cog("ai") or bot.get_cog("AIChat") or bot.get_cog("AI")
                    if ai_cog and hasattr(ai_cog, "invalidate_config_cache"):
                        ai_cog.invalidate_config_cache(guild_id)
                    try:
                        from utils.ai_cache import ai_cache
                        ai_cache.invalidate_ai_config(guild_id)
                        ai_cache.invalidate_server_context(guild_id)
                    except Exception:
                        pass

                # Counting
                if mod_lower in (None, "counting"):
                    cnt_cog = bot.get_cog("counting") or bot.get_cog("Counting")
                    if cnt_cog and hasattr(cnt_cog, "invalidate_config_cache"):
                        cnt_cog.invalidate_config_cache(guild_id)

                # Invites
                if mod_lower in (None, "invites", "invite"):
                    inv_cog = bot.get_cog("invites") or bot.get_cog("Invites")
                    if inv_cog and hasattr(inv_cog, "invalidate_config_cache"):
                        inv_cog.invalidate_config_cache(guild_id)
                    tracker = getattr(bot, "invite_tracker", None) or (getattr(inv_cog, "tracker", None) if inv_cog else None)
                    if tracker and hasattr(tracker, "invalidate_config_cache"):
                        tracker.invalidate_config_cache(guild_id)



            # 3. AutoLog dispatcher (uses class-level cache)
            if module is None or module.lower() == "autolog":
                try:
                    from utils.autolog_dispatcher import AutoLogDispatcher
                    AutoLogDispatcher.invalidate_config_cache(guild_id)
                except Exception:
                    pass

            # 4. CommandGate in-memory rules cache
            if module is None or module.lower() in ("modules", "commands", "rules"):
                try:
                    from utils.command_gate import CommandGate
                    CommandGate.invalidate(guild_id)
                except Exception:
                    pass

            # 5. GuildRegistry in-memory state cache (also drops CommandGate state)
            if bot is not None and getattr(bot, "guild_registry", None):
                bot.guild_registry.invalidate(guild_id)

            # 6. Censor in-memory cache
            if module is None or module.lower() in ("censor", "server"):
                try:
                    from utils.censor import invalidate_censor_cache
                    invalidate_censor_cache(guild_id)
                except Exception:
                    pass

        except Exception as e:
            logger.warning(f"Error during cache invalidation for guild {guild_id}: {e}")
        finally:
            cls._active_invalidations.discard(key)
