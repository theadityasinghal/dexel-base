import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class ServerMixin:
    pool: Any

    # Greetings config lives in utils/modules/specs/greetings.py (get_module_config / update_module_config).

    # --- Counting Game (Supabase) ---
    async def get_counting_state(self, guild_id: int) -> Dict[str, Any]:
        """Game state only (count, last counter, high score). The channel is config: get_module_config("counting")."""
        query = """
            SELECT current_count, last_user_id, last_message_id, high_score
            FROM counting
            WHERE guild_id = $1
        """
        row = await self.pool.fetchrow(query, guild_id)
        if not row:
            return {"current_count": 0, "last_user_id": None, "last_message_id": None, "high_score": 0}
        return {
            "current_count": int(row["current_count"] or 0),
            "last_user_id": row["last_user_id"],
            "last_message_id": row["last_message_id"],
            "high_score": int(row["high_score"] or 0),
        }


    async def reset_count(self, guild_id: int) -> None:
        """Reset the server's current count to 0, preserving high_score."""
        query = """
            UPDATE counting
            SET current_count = 0, last_user_id = NULL, last_message_id = NULL, updated_at = NOW()
            WHERE guild_id = $1
        """
        await self.pool.execute(query, guild_id)

    async def advance_count(
        self,
        guild_id: int,
        user_id: int,
        new_count: int,
        message_id: Optional[int] = None,
    ) -> None:
        """Advance the count, update the last user/message, and bump high_score if exceeded."""
        query = """
            UPDATE counting
            SET current_count = $2::BIGINT,
                last_user_id = $3,
                last_message_id = $4,
                high_score = GREATEST(high_score::BIGINT, $2::BIGINT),
                updated_at = NOW()
            WHERE guild_id = $1
        """
        await self.pool.execute(query, guild_id, new_count, user_id, message_id)

    async def set_count_manually(self, guild_id: int, new_count: int) -> None:
        """Manually set the current count for a guild (e.g. from the admin dashboard)."""
        query = """
            UPDATE counting
            SET current_count = $2::BIGINT,
                last_user_id = NULL,
                last_message_id = NULL,
                high_score = GREATEST(high_score::BIGINT, $2::BIGINT),
                updated_at = NOW()
            WHERE guild_id = $1
        """
        await self.pool.execute(query, guild_id, new_count)

    # --- Server Rules (Supabase) ---
    async def get_server_rules(self, guild_id: int) -> str:
        """Retrieve server rules text."""
        row = await self.pool.fetchrow(
            "SELECT rules FROM server_profile WHERE guild_id = $1",
            guild_id,
        )
        return row["rules"] if row else ""

    async def set_server_rules(self, guild_id: int, rules: str, updated_by: Optional[int] = None) -> None:
        """Save or update server rules text."""
        await self.pool.execute(
            """
            INSERT INTO server_profile (guild_id, rules, rules_updated_by, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (guild_id)
            DO UPDATE SET rules = EXCLUDED.rules, rules_updated_by = EXCLUDED.rules_updated_by, updated_at = NOW()
            """,
            guild_id,
            rules,
            updated_by,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_server_context(guild_id)
        except Exception:
            pass
        try:
            from utils.config_cache import ConfigCacheManager
            ConfigCacheManager.clear_api_cache(guild_id)
        except Exception:
            pass

    # --- Server Info (Supabase) ---
    async def get_server_info(self, guild_id: int) -> Optional[Dict[str, Any]]:
        row = await self.pool.fetchrow(
            "SELECT info, info_updated_by, updated_at FROM server_profile WHERE guild_id = $1 AND info <> ''",
            guild_id,
        )
        if not row:
            return None
        return {
            "info": row["info"],
            "updated_by": row["info_updated_by"],
            "updated_at": row["updated_at"],
        }

    async def get_server_info_text(self, guild_id: int) -> str:
        row = await self.pool.fetchrow(
            "SELECT info FROM server_profile WHERE guild_id = $1",
            guild_id,
        )
        return row["info"] if row else ""

    async def set_server_info(self, guild_id: int, info: str, updated_by: Optional[int] = None) -> None:
        await self.pool.execute(
            """
            INSERT INTO server_profile (guild_id, info, info_updated_by, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (guild_id)
            DO UPDATE SET info = EXCLUDED.info, info_updated_by = EXCLUDED.info_updated_by, updated_at = NOW()
            """,
            guild_id,
            info,
            updated_by,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_server_context(guild_id)
        except Exception:
            pass
        try:
            from utils.config_cache import ConfigCacheManager
            ConfigCacheManager.clear_api_cache(guild_id)
        except Exception:
            pass

    async def set_server_info_text(self, guild_id: int, info: str, updated_by: Optional[int] = None) -> None:
        """Alias for set_server_info."""
        await self.set_server_info(guild_id, info, updated_by)

    async def get_all_guild_censor_settings(self) -> List[Dict[str, Any]]:
        """Retrieves all non-off guild censor settings for startup cache warmup."""
        rows = await self.pool.fetch(
            "SELECT guild_id, censor_mode AS mode FROM server_profile WHERE censor_mode IN ('censored', 'clean')"
        )
        return [dict(r) for r in rows]

    async def get_guild_censor_mode(self, guild_id: int) -> str:
        """Retrieves the censor mode for a guild ('off', 'censored', 'clean'). Defaults to 'off'."""
        row = await self.pool.fetchrow(
            "SELECT censor_mode AS mode FROM server_profile WHERE guild_id = $1",
            guild_id,
        )
        if row and row.get("mode"):
            val = str(row["mode"]).strip().lower()
            if val in ("off", "censored", "clean"):
                return val
        return "off"

    async def set_guild_censor_mode(self, guild_id: int, mode: str) -> None:
        """Sets the censor mode for a guild ('off', 'censored', 'clean')."""
        val = mode.strip().lower() if mode and str(mode).strip().lower() in ("off", "censored", "clean") else "off"
        await self.pool.execute(
            """
            INSERT INTO server_profile (guild_id, censor_mode, updated_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT (guild_id)
            DO UPDATE SET censor_mode = EXCLUDED.censor_mode, updated_at = NOW()
            """,
            guild_id,
            val,
        )
        try:
            from utils.censor import set_cached_censor_mode
            set_cached_censor_mode(guild_id, val)
        except Exception:
            pass
        try:
            from utils.config_cache import ConfigCacheManager
            ConfigCacheManager.invalidate_guild(None, guild_id, "censor")
        except Exception:
            pass
