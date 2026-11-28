import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class StarboardMixin:
    pool: Any

    # Config: get_module_config / update_module_config("starboard", ...) (utils/db/mixins/module_config.py).

    async def get_starboard_entry(self, message_id: int) -> Optional[Dict[str, Any]]:
        """Retrieve the starboard mapping entry for an original message, if starred."""
        row = await self.pool.fetchrow(
            """
            SELECT message_id, guild_id, channel_id, author_id,
                   starboard_channel_id, starboard_message_id, star_count
            FROM starboard_messages
            WHERE message_id = $1
            """,
            message_id,
        )
        return dict(row) if row else None

    async def upsert_starboard_entry(
        self,
        guild_id: int,
        channel_id: int,
        message_id: int,
        author_id: int,
        starboard_channel_id: int,
        starboard_message_id: int,
        star_count: int,
    ) -> None:
        """Insert or refresh the starboard mapping row for a newly posted starboard message."""
        await self.pool.execute(
            """
            INSERT INTO starboard_messages
                (guild_id, channel_id, message_id, author_id, starboard_channel_id, starboard_message_id, star_count)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (message_id) DO UPDATE SET
                starboard_channel_id = EXCLUDED.starboard_channel_id,
                starboard_message_id = EXCLUDED.starboard_message_id,
                star_count = EXCLUDED.star_count,
                updated_at = NOW()
            """,
            guild_id, channel_id, message_id, author_id, starboard_channel_id, starboard_message_id, star_count,
        )

    async def update_starboard_count(self, message_id: int, star_count: int) -> None:
        """Persist the latest star count for a tracked starred message."""
        await self.pool.execute(
            """
            UPDATE starboard_messages
            SET star_count = $2, updated_at = NOW()
            WHERE message_id = $1
            """,
            message_id, star_count,
        )

    async def delete_starboard_entry(self, message_id: int) -> None:
        """Delete the starboard mapping entry for a message."""
        await self.pool.execute(
            """
            DELETE FROM starboard_messages
            WHERE message_id = $1
            """,
            message_id,
        )

    async def get_starboard_leaderboard(self, guild_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        """Top most-starred authors in a guild, ranked by cumulative stars received."""
        rows = await self.pool.fetch(
            """
            SELECT author_id,
                   COUNT(*)::int AS starred_messages,
                   COALESCE(SUM(star_count), 0)::int AS total_stars
            FROM starboard_messages
            WHERE guild_id = $1 AND star_count > 0
            GROUP BY author_id
            ORDER BY total_stars DESC, starred_messages DESC
            LIMIT $2
            """,
            guild_id, limit,
        )
        return [dict(r) for r in rows]

    async def get_starboard_top_messages(self, guild_id: int, limit: int = 3) -> List[Dict[str, Any]]:
        """Highest-starred individual messages in a guild."""
        rows = await self.pool.fetch(
            """
            SELECT message_id, channel_id, author_id, star_count
            FROM starboard_messages
            WHERE guild_id = $1 AND star_count > 0
            ORDER BY star_count DESC, starred_at DESC
            LIMIT $2
            """,
            guild_id, limit,
        )
        return [dict(r) for r in rows]

    async def get_starboard_stats(self, guild_id: int) -> Dict[str, int]:
        """Aggregate starboard totals for a guild."""
        row = await self.pool.fetchrow(
            """
            SELECT COUNT(*)::int AS starred_messages,
                   COALESCE(SUM(star_count), 0)::int AS total_stars,
                   COUNT(DISTINCT author_id)::int AS unique_authors
            FROM starboard_messages
            WHERE guild_id = $1 AND star_count > 0
            """,
            guild_id,
        )
        if not row:
            return {"starred_messages": 0, "total_stars": 0, "unique_authors": 0}
        return dict(row)

