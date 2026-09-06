import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class ServerMixin:
    pool: Any

    # --- Greetings Config (Supabase) ---
    async def get_greetings_config(self, guild_id: int) -> Dict[str, Any]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT join_channel_id, join_message, join_format, join_accent_color, join_ping_mode, join_auto_delete_sec,
                       leave_channel_id, leave_message, leave_format, leave_accent_color, leave_ping_mode,
                       auto_roles, delayed_auto_roles, delayed_role_delay_sec,
                       verify_gate_enabled, verify_role_id
                FROM greetings_config
                WHERE guild_id = $1
                """,
                guild_id,
            )
            if not row:
                return {
                    "join_channel_id": None,
                    "join_message": None,
                    "join_format": "basic",
                    "join_accent_color": "#5865F2",
                    "join_ping_mode": "outside",
                    "join_auto_delete_sec": 0,
                    "leave_channel_id": None,
                    "leave_message": None,
                    "leave_format": "basic",
                    "leave_accent_color": "#ED4245",
                    "leave_ping_mode": "none",
                    "auto_roles": [],
                    "delayed_auto_roles": [],
                    "delayed_role_delay_sec": 0,
                    "verify_gate_enabled": False,
                    "verify_role_id": None,
                }
            
            auto_roles = json.loads(row["auto_roles"]) if isinstance(row["auto_roles"], str) else (row["auto_roles"] or [])
            delayed_roles = json.loads(row["delayed_auto_roles"]) if isinstance(row["delayed_auto_roles"], str) else (row["delayed_auto_roles"] or [])

            return {
                "join_channel_id": row["join_channel_id"],
                "join_message": row["join_message"],
                "join_format": row.get("join_format") or "basic",
                "join_accent_color": row.get("join_accent_color") or "#5865F2",
                "join_ping_mode": row.get("join_ping_mode") or "outside",
                "join_auto_delete_sec": row.get("join_auto_delete_sec") or 0,
                "leave_channel_id": row["leave_channel_id"],
                "leave_message": row["leave_message"],
                "leave_format": row.get("leave_format") or "basic",
                "leave_accent_color": row.get("leave_accent_color") or "#ED4245",
                "leave_ping_mode": row.get("leave_ping_mode") or "none",
                "auto_roles": auto_roles,
                "delayed_auto_roles": delayed_roles,
                "delayed_role_delay_sec": row.get("delayed_role_delay_sec") or 0,
                "verify_gate_enabled": bool(row.get("verify_gate_enabled")),
                "verify_role_id": row.get("verify_role_id"),
            }

    async def update_greetings_config(self, guild_id: int, **kwargs) -> None:
        """Update any subset of greetings configuration parameters atomically."""
        if not kwargs:
            return

        columns = []
        values = [guild_id]
        idx = 2

        for key, val in kwargs.items():
            if key in ("auto_roles", "delayed_auto_roles") and isinstance(val, (list, tuple)):
                val = json.dumps(val)
            columns.append(f"{key} = ${idx}")
            values.append(val)
            idx += 1

        cols_str = ", ".join(columns)
        insert_cols = ", ".join(["guild_id"] + list(kwargs.keys()))
        insert_vals = ", ".join([f"${i}" for i in range(1, idx)])
        
        query = f"""
            INSERT INTO greetings_config ({insert_cols})
            VALUES ({insert_vals})
            ON CONFLICT (guild_id) DO UPDATE SET {cols_str}
        """
        await self.pool.execute(query, *values)

    # --- Counting Game (Supabase) ---
    async def _ensure_counting_columns(self) -> None:
        """Self-healing migration: ensure counting table has all required columns and consistent types."""
        try:
            await self.pool.execute(
                """
                ALTER TABLE counting ADD COLUMN IF NOT EXISTS channel_id BIGINT;
                ALTER TABLE counting ADD COLUMN IF NOT EXISTS current_count BIGINT NOT NULL DEFAULT 0;
                ALTER TABLE counting ADD COLUMN IF NOT EXISTS last_user_id BIGINT;
                ALTER TABLE counting ADD COLUMN IF NOT EXISTS last_message_id BIGINT DEFAULT NULL;
                ALTER TABLE counting ADD COLUMN IF NOT EXISTS high_score BIGINT NOT NULL DEFAULT 0;
                ALTER TABLE counting ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
                ALTER TABLE counting ALTER COLUMN current_count TYPE BIGINT;
                ALTER TABLE counting ALTER COLUMN high_score TYPE BIGINT;
                """
            )
        except Exception as e:
            logger.warning(f"Failed to auto-migrate counting columns: {e}")

    async def get_counting_config(self, guild_id: int) -> Dict[str, Any]:
        """Retrieve counting configuration for a guild with default fallbacks."""
        query = """
            SELECT current_count, last_user_id, last_message_id, channel_id, high_score
            FROM counting
            WHERE guild_id = $1
        """
        try:
            row = await self.pool.fetchrow(query, guild_id)
        except (asyncpg.UndefinedColumnError, asyncpg.AmbiguousParameterError):
            await self._ensure_counting_columns()
            row = await self.pool.fetchrow(query, guild_id)

        if not row:
            return {
                "guild_id": guild_id,
                "channel_id": None,
                "current_count": 0,
                "last_user_id": None,
                "last_message_id": None,
                "high_score": 0,
            }
        return dict(row)

    async def set_counting_channel(self, guild_id: int, channel_id: Optional[int]) -> None:
        """Designate the counting channel for a guild, preserving existing scores on re-link."""
        query = """
            INSERT INTO counting (guild_id, channel_id, current_count, last_user_id, last_message_id, high_score, updated_at)
            VALUES ($1, $2, 0, NULL, NULL, 0, NOW())
            ON CONFLICT (guild_id)
            DO UPDATE SET channel_id = $2, updated_at = NOW()
        """
        try:
            await self.pool.execute(query, guild_id, channel_id)
        except (asyncpg.UndefinedColumnError, asyncpg.AmbiguousParameterError):
            await self._ensure_counting_columns()
            await self.pool.execute(query, guild_id, channel_id)

    async def disable_counting_channel(self, guild_id: int) -> None:
        """Disable counting for a guild by unsetting the channel."""
        query = "UPDATE counting SET channel_id = NULL, updated_at = NOW() WHERE guild_id = $1"
        try:
            await self.pool.execute(query, guild_id)
        except (asyncpg.UndefinedColumnError, asyncpg.AmbiguousParameterError):
            await self._ensure_counting_columns()
            await self.pool.execute(query, guild_id)

    async def reset_count(self, guild_id: int) -> None:
        """Reset the server's current count to 0, preserving high_score."""
        query = """
            UPDATE counting
            SET current_count = 0, last_user_id = NULL, last_message_id = NULL, updated_at = NOW()
            WHERE guild_id = $1
        """
        try:
            await self.pool.execute(query, guild_id)
        except (asyncpg.UndefinedColumnError, asyncpg.AmbiguousParameterError):
            await self._ensure_counting_columns()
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
        try:
            await self.pool.execute(query, guild_id, new_count, user_id, message_id)
        except (asyncpg.UndefinedColumnError, asyncpg.AmbiguousParameterError):
            await self._ensure_counting_columns()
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
        try:
            await self.pool.execute(query, guild_id, new_count)
        except (asyncpg.UndefinedColumnError, asyncpg.AmbiguousParameterError):
            await self._ensure_counting_columns()
            await self.pool.execute(query, guild_id, new_count)

    # --- Server Rules (Supabase) ---
    async def get_server_rules(self, guild_id: int) -> str:
        """Retrieve server rules text."""
        row = await self.pool.fetchrow(
            "SELECT rules FROM server_rules WHERE guild_id = $1",
            guild_id,
        )
        return row["rules"] if row else ""

    async def set_server_rules(self, guild_id: int, rules: str, updated_by: Optional[int] = None) -> None:
        """Save or update server rules text."""
        await self.pool.execute(
            """
            INSERT INTO server_rules (guild_id, rules, updated_by, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (guild_id)
            DO UPDATE SET rules = EXCLUDED.rules, updated_by = EXCLUDED.updated_by, updated_at = NOW()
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

    # --- Server Info (Supabase) ---
    async def get_server_info(self, guild_id: int) -> Optional[Dict[str, Any]]:
        row = await self.pool.fetchrow(
            "SELECT info, updated_by, updated_at FROM server_info WHERE guild_id = $1",
            guild_id,
        )
        if not row:
            return None
        return {
            "info": row["info"],
            "updated_by": row["updated_by"],
            "updated_at": row["updated_at"],
        }

    async def get_server_info_text(self, guild_id: int) -> str:
        row = await self.pool.fetchrow(
            "SELECT info FROM server_info WHERE guild_id = $1",
            guild_id,
        )
        return row["info"] if row else ""

    async def set_server_info(self, guild_id: int, info: str, updated_by: Optional[int] = None) -> None:
        await self.pool.execute(
            """
            INSERT INTO server_info (guild_id, info, updated_by, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (guild_id)
            DO UPDATE SET info = EXCLUDED.info, updated_by = EXCLUDED.updated_by, updated_at = NOW()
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

    async def set_server_info_text(self, guild_id: int, info: str, updated_by: Optional[int] = None) -> None:
        """Alias for set_server_info."""
        await self.set_server_info(guild_id, info, updated_by)

