import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class StarboardMixin:
    pool: Any

    # --- Starboard (Supabase) ---
    async def get_starboard_config(self, guild_id: int) -> Dict[str, Any]:
        """Retrieve the Starboard configuration for a guild with default fallbacks."""
        row = await self.pool.fetchrow(
            """
            SELECT channel_id, star_emoji, threshold, ignore_channels,
                   allow_self_star, allow_bots, enabled
            FROM starboard_config
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {
                "guild_id": guild_id,
                "channel_id": None,
                "star_emoji": "⭐",
                "threshold": 3,
                "ignore_channels": [],
                "allow_self_star": True,
                "allow_bots": False,
                "enabled": True,
            }

        ignore_channels = row["ignore_channels"]
        if isinstance(ignore_channels, str):
            try:
                ignore_channels = json.loads(ignore_channels)
            except Exception:
                ignore_channels = []
        elif not isinstance(ignore_channels, (list, tuple, set)):
            ignore_channels = []

        clean_ignore = []
        for c in ignore_channels:
            try:
                clean_ignore.append(int(c))
            except (ValueError, TypeError):
                pass

        return {
            "guild_id": guild_id,
            "channel_id": row["channel_id"],
            "star_emoji": str(row["star_emoji"] or "⭐"),
            "threshold": int(row["threshold"] or 3),
            "ignore_channels": clean_ignore,
            "allow_self_star": bool(row["allow_self_star"]),
            "allow_bots": bool(row["allow_bots"]),
            "enabled": bool(row["enabled"]),
        }

    async def update_starboard_config(self, guild_id: int, **kwargs) -> None:
        """Update any subset of Starboard configuration parameters atomically."""
        ALLOWED_STARBOARD_COLUMNS = {
            "channel_id",
            "star_emoji",
            "threshold",
            "ignore_channels",
            "allow_self_star",
            "allow_bots",
            "enabled",
        }
        clean_kwargs = {k: v for k, v in kwargs.items() if k in ALLOWED_STARBOARD_COLUMNS}
        if not clean_kwargs:
            return

        columns = []
        values = [guild_id]
        idx = 2

        for key, val in clean_kwargs.items():
            if key == "ignore_channels" and isinstance(val, (list, tuple, set)):
                clean_ids = []
                for c in val:
                    try:
                        clean_ids.append(int(c))
                    except (ValueError, TypeError):
                        pass
                val = json.dumps(clean_ids)
            columns.append(f"{key} = ${idx}")
            values.append(val)
            idx += 1

        cols_str = ", ".join(columns) + ", updated_at = NOW()"
        insert_cols = ", ".join(["guild_id"] + list(clean_kwargs.keys()))
        insert_vals = ", ".join([f"${i}" for i in range(1, idx)])

        query = f"""
            INSERT INTO starboard_config ({insert_cols})
            VALUES ({insert_vals})
            ON CONFLICT (guild_id) DO UPDATE SET {cols_str}
        """
        await self.pool.execute(query, *values)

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

