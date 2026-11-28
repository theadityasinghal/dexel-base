import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class AFKMixin:
    pool: Any

    # =========================================================================
    # AFK SYSTEM METHODS
    # =========================================================================
    async def get_afk_user_config(self, user_id: int) -> Dict[str, Any]:
        """Fetch user-specific AFK preferences (embed title, auto-nick, notify)."""
        row = await self.pool.fetchrow(
            "SELECT user_id, afk_embed_title AS embed_title, afk_nick_change AS nick_change, "
            "afk_notify_on_clear AS notify_on_clear FROM user_settings WHERE user_id = $1",
            user_id,
        )
        if not row:
            return {
                "user_id": user_id,
                "embed_title": None,
                "nick_change": True,
                "notify_on_clear": True,
            }
        return {
            "user_id": row["user_id"],
            "embed_title": row["embed_title"],
            "nick_change": bool(row["nick_change"]),
            "notify_on_clear": bool(row["notify_on_clear"]),
        }

    async def update_afk_user_config(self, user_id: int, **kwargs: Any) -> None:
        """Upsert user AFK preferences."""
        allowed_fields = {"embed_title", "nick_change", "notify_on_clear"}
        updates = {k: v for k, v in kwargs.items() if k in allowed_fields}
        if not updates:
            return

        set_clauses = [f"afk_{k} = ${i+2}" for i, k in enumerate(updates.keys())]
        values = list(updates.values())

        cols = ["user_id"] + [f"afk_{k}" for k in updates]
        placeholders = [f"${i+1}" for i in range(len(cols))]

        query = f"""
            INSERT INTO user_settings ({', '.join(cols)}, updated_at)
            VALUES ({', '.join(placeholders)}, NOW())
            ON CONFLICT (user_id)
            DO UPDATE SET {', '.join(set_clauses)}, updated_at = NOW()
        """
        await self.pool.execute(query, user_id, *values)

    async def set_afk_user(
        self,
        user_id: int,
        guild_id: Optional[int],
        reason: str = "Away from keyboard",
        original_nickname: Optional[str] = None,
        is_global: bool = True,
        expires_at: Optional[datetime] = None,
    ) -> None:
        """Set or update an AFK record for a user (guild_id=0 for global)."""
        target_guild_id = 0 if is_global or guild_id is None else guild_id
        await self.pool.execute(
            """
            INSERT INTO afk_users (user_id, guild_id, reason, since, original_nickname, is_global, expires_at)
            VALUES ($1, $2, $3, NOW(), $4, $5, $6)
            ON CONFLICT (user_id, guild_id)
            DO UPDATE SET
                reason = EXCLUDED.reason,
                since = NOW(),
                original_nickname = COALESCE(EXCLUDED.original_nickname, afk_users.original_nickname),
                is_global = EXCLUDED.is_global,
                expires_at = EXCLUDED.expires_at
            """,
            user_id,
            target_guild_id,
            reason,
            original_nickname,
            is_global,
            expires_at,
        )

    async def get_afk_entries_for_user(self, user_id: int) -> List[Dict[str, Any]]:
        """Get all active AFK records for a user (global and server-specific)."""
        rows = await self.pool.fetch(
            """
            SELECT user_id, guild_id, reason, since, original_nickname, is_global, expires_at
            FROM afk_users
            WHERE user_id = $1
            ORDER BY is_global DESC, since ASC
            """,
            user_id,
        )
        return [dict(r) for r in rows]

    async def get_all_active_afk_entries(self) -> List[Dict[str, Any]]:
        """Get all active AFK records for warming the in-memory cache."""
        rows = await self.pool.fetch(
            """
            SELECT user_id, guild_id, reason, since, original_nickname, is_global, expires_at
            FROM afk_users
            """
        )
        return [dict(r) for r in rows]

    async def get_guild_afk_entries(self, guild_id: int) -> List[Dict[str, Any]]:
        """Get all active AFK records visible in a specific guild (global + this guild)."""
        rows = await self.pool.fetch(
            """
            SELECT user_id, guild_id, reason, since, original_nickname, is_global, expires_at
            FROM afk_users
            WHERE is_global = TRUE OR guild_id = $1
            ORDER BY since DESC
            """,
            guild_id,
        )
        return [dict(r) for r in rows]

    async def clear_afk_user(
        self,
        user_id: int,
        guild_id: Optional[int] = None,
        clear_all: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Remove AFK record(s) for a user and return the deleted rows.
        - If clear_all is True: removes all rows for user_id.
        - If guild_id is provided and > 0: removes row for (user_id, guild_id).
        - If guild_id is None or 0: removes global row (user_id, 0).
        """
        if clear_all:
            rows = await self.pool.fetch(
                """
                DELETE FROM afk_users
                WHERE user_id = $1
                RETURNING user_id, guild_id, reason, since, original_nickname, is_global, expires_at
                """,
                user_id,
            )
        elif guild_id and guild_id > 0:
            rows = await self.pool.fetch(
                """
                DELETE FROM afk_users
                WHERE user_id = $1 AND guild_id = $2
                RETURNING user_id, guild_id, reason, since, original_nickname, is_global, expires_at
                """,
                user_id,
                guild_id,
            )
        else:
            rows = await self.pool.fetch(
                """
                DELETE FROM afk_users
                WHERE user_id = $1 AND (guild_id = 0 OR is_global = TRUE)
                RETURNING user_id, guild_id, reason, since, original_nickname, is_global, expires_at
                """,
                user_id,
            )
        return [dict(r) for r in rows]

    async def log_afk_mention(
        self,
        user_id: int,
        guild_id: int,
        channel_id: int,
        message_id: int,
        author_id: int,
        author_name: str,
        jump_url: str,
        content_snippet: str,
    ) -> None:
        """Record a mention for an AFK user to their ping inbox."""
        await self.pool.execute(
            """
            INSERT INTO afk_mentions (
                user_id, guild_id, channel_id, message_id,
                author_id, author_name, jump_url, content_snippet, created_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NOW())
            """,
            user_id,
            guild_id,
            channel_id,
            message_id,
            author_id,
            author_name,
            jump_url,
            content_snippet,
        )

    async def get_afk_mentions(self, user_id: int) -> List[Dict[str, Any]]:
        """Retrieve all logged mentions for an AFK user, newest first."""
        rows = await self.pool.fetch(
            """
            SELECT id, user_id, guild_id, channel_id, message_id, author_id, author_name, jump_url, content_snippet, created_at
            FROM afk_mentions
            WHERE user_id = $1
            ORDER BY created_at DESC
            """,
            user_id,
        )
        return [dict(r) for r in rows]

    async def clear_afk_mentions(self, user_id: int) -> List[Dict[str, Any]]:
        """Retrieve and purge all logged mentions for a user."""
        rows = await self.pool.fetch(
            """
            DELETE FROM afk_mentions
            WHERE user_id = $1
            RETURNING id, user_id, guild_id, channel_id, message_id, author_id, author_name, jump_url, content_snippet, created_at
            """,
            user_id,
        )
        return [dict(r) for r in rows]

    async def get_and_clear_expired_afk_entries(self) -> List[Dict[str, Any]]:
        """Fetch and delete all AFK entries whose expiration time has passed."""
        rows = await self.pool.fetch(
            """
            DELETE FROM afk_users
            WHERE expires_at IS NOT NULL AND expires_at <= NOW()
            RETURNING user_id, guild_id, reason, since, original_nickname, is_global, expires_at
            """
        )
        return [dict(r) for r in rows]

