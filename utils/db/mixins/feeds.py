import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class FeedsMixin:
    pool: Any

    # --- Feeds System (Reddit, etc.) ---
    async def get_guild_feed_subscriptions(self, guild_id: int) -> List[asyncpg.Record]:
        """Fetches all feed subscriptions for a specific guild."""
        return await self.pool.fetch(
            """
            SELECT id, guild_id, channel_id, feed_type, source_id, ping_role_id,
                   custom_message, flair_filter, use_webhook, total_posts_delivered,
                   enabled, last_error, consecutive_errors,
                   created_at, updated_at
            FROM feed_subscriptions
            WHERE guild_id = $1
            ORDER BY created_at ASC;
            """,
            guild_id,
        )

    async def get_feed_subscription(self, feed_id: int) -> Optional[asyncpg.Record]:
        """Fetches a single feed subscription by ID."""
        return await self.pool.fetchrow(
            """
            SELECT id, guild_id, channel_id, feed_type, source_id, ping_role_id,
                   custom_message, flair_filter, use_webhook, total_posts_delivered,
                   enabled, last_error, consecutive_errors,
                   created_at, updated_at
            FROM feed_subscriptions
            WHERE id = $1;
            """,
            feed_id,
        )

    async def get_guild_feed_count(self, guild_id: int) -> int:
        """Returns total active feed count for a guild."""
        row = await self.pool.fetchrow(
            "SELECT COUNT(*) as count FROM feed_subscriptions WHERE guild_id = $1",
            guild_id,
        )
        return row["count"] if row else 0

    async def create_feed_subscription(
        self,
        guild_id: int,
        channel_id: int,
        feed_type: str,
        source_id: str,
        ping_role_id: Optional[int] = None,
        custom_message: Optional[str] = None,
        flair_filter: Optional[str] = None,
        use_webhook: bool = False,
    ) -> int:
        """Creates a new feed subscription and returns its ID."""
        feed_type_clean = feed_type.strip().lower()
        if feed_type_clean == "reddit":
            clean_source = source_id.strip().lower().removeprefix("r/").removeprefix("/")
        else:
            clean_source = source_id.strip()

        row = await self.pool.fetchrow(
            """
            INSERT INTO feed_subscriptions (
                guild_id, channel_id, feed_type, source_id, ping_role_id,
                custom_message, flair_filter, use_webhook, total_posts_delivered,
                enabled, created_at, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 0, TRUE, NOW(), NOW())
            RETURNING id;
            """,
            guild_id,
            channel_id,
            feed_type_clean,
            clean_source,
            ping_role_id,
            custom_message,
            flair_filter.strip() if flair_filter else None,
            use_webhook,
        )
        return row["id"]

    async def update_feed_subscription(self, feed_id: int, guild_id: Optional[int] = None, **kwargs: Any) -> None:
        """Dynamically updates fields for a feed subscription with optional guild isolation check."""
        if not kwargs:
            return

        set_clauses = []
        values = []
        for i, (key, value) in enumerate(kwargs.items(), start=1):
            if key == "source_id" and isinstance(value, str):
                value = value.strip().removeprefix("r/").removeprefix("/")
            elif key == "flair_filter" and isinstance(value, str):
                value = value.strip() if value.strip() else None
            set_clauses.append(f"{key} = ${i}")
            values.append(value)

        set_clauses.append("updated_at = NOW()")
        where_clauses = [f"id = ${len(values) + 1}"]
        values.append(feed_id)

        if guild_id is not None:
            where_clauses.append(f"guild_id = ${len(values) + 1}")
            values.append(guild_id)

        query = f"UPDATE feed_subscriptions SET {', '.join(set_clauses)} WHERE {' AND '.join(where_clauses)};"
        await self.pool.execute(query, *values)

    async def delete_feed_subscription(self, feed_id: int, guild_id: Optional[int] = None) -> bool:
        """Deletes a feed subscription by ID with optional guild isolation. Associated seen posts are deleted via cascade."""
        if guild_id is not None:
            res = await self.pool.execute("DELETE FROM feed_subscriptions WHERE id = $1 AND guild_id = $2;", feed_id, guild_id)
        else:
            res = await self.pool.execute("DELETE FROM feed_subscriptions WHERE id = $1;", feed_id)
        return "DELETE 1" in res

    async def get_all_active_feed_subscriptions(self) -> List[asyncpg.Record]:
        """Fetches all active feed subscriptions across all guilds with auto-retry on transient connection disconnects."""
        for attempt in range(2):
            try:
                return await self.pool.fetch(
                    """
                    SELECT id, guild_id, channel_id, feed_type, source_id, ping_role_id,
                           custom_message, flair_filter, use_webhook, total_posts_delivered,
                           enabled, last_error, consecutive_errors,
                           created_at, updated_at
                    FROM feed_subscriptions
                    WHERE enabled = TRUE
                    ORDER BY source_id ASC;
                    """
                )
            except (asyncpg.ConnectionDoesNotExistError, ConnectionResetError, OSError):
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                raise

    async def get_seen_post_ids(self, feed_id: int, post_ids: List[str]) -> set[str]:
        """Returns the subset of post_ids that have already been seen for a feed."""
        if not post_ids:
            return set()
        rows = await self.pool.fetch(
            """
            SELECT post_id FROM feed_seen_posts
            WHERE feed_id = $1 AND post_id = ANY($2::varchar[]);
            """,
            feed_id,
            post_ids,
        )
        return {r["post_id"] for r in rows}

    async def mark_posts_seen(self, feed_id: int, post_ids: List[str]) -> None:
        """Marks a batch of post IDs as seen for a feed."""
        if not post_ids:
            return
        records = [(feed_id, pid) for pid in post_ids]
        await self.pool.executemany(
            """
            INSERT INTO feed_seen_posts (feed_id, post_id, seen_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT (feed_id, post_id) DO NOTHING;
            """,
            records,
        )

    async def record_feed_posts_delivered(self, feed_id: int, post_ids: List[str]) -> None:
        """Atomically marks post IDs seen, increments total delivered count, and clears error state."""
        if not post_ids:
            return
        records = [(feed_id, pid) for pid in post_ids]
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.executemany(
                    """
                    INSERT INTO feed_seen_posts (feed_id, post_id, seen_at)
                    VALUES ($1, $2, NOW())
                    ON CONFLICT (feed_id, post_id) DO NOTHING;
                    """,
                    records,
                )
                await conn.execute(
                    """
                    UPDATE feed_subscriptions
                    SET total_posts_delivered = total_posts_delivered + $2,
                        last_error = NULL,
                        consecutive_errors = 0,
                        updated_at = NOW()
                    WHERE id = $1;
                    """,
                    feed_id,
                    len(post_ids),
                )

    async def record_feed_error(self, feed_id: int, error_msg: str, auto_pause_threshold: int = 5) -> None:
        """Records an error for a feed and auto-disables if threshold reached."""
        await self.pool.execute(
            """
            UPDATE feed_subscriptions
            SET last_error = $2,
                consecutive_errors = consecutive_errors + 1,
                enabled = CASE WHEN consecutive_errors + 1 >= $3 THEN FALSE ELSE enabled END,
                updated_at = NOW()
            WHERE id = $1;
            """,
            feed_id,
            error_msg[:255],
            auto_pause_threshold,
        )

    async def clear_feed_error(self, feed_id: int) -> None:
        """Clears error state for a feed when a dispatch succeeds."""
        await self.pool.execute(
            """
            UPDATE feed_subscriptions
            SET last_error = NULL,
                consecutive_errors = 0,
                updated_at = NOW()
            WHERE id = $1 AND (last_error IS NOT NULL OR consecutive_errors > 0);
            """,
            feed_id,
        )

    async def prune_old_seen_posts(self, days: int = 14) -> int:
        """
        Prunes seen post records older than X days, while preserving the 25 most recent
        entries per feed to prevent zombie reposts on low-frequency channels.
        """
        res = await self.pool.execute(
            """
            DELETE FROM feed_seen_posts
            WHERE seen_at < NOW() - INTERVAL '1 day' * $1
              AND (feed_id, post_id) NOT IN (
                  SELECT feed_id, post_id
                  FROM (
                      SELECT feed_id, post_id,
                             ROW_NUMBER() OVER (PARTITION BY feed_id ORDER BY seen_at DESC) as rn
                      FROM feed_seen_posts
                  ) sub
                  WHERE rn <= 25
              );
            """,
            days,
        )
        try:
            return int(res.split(" ")[1])
        except Exception:
            return 0

    # --- Global Blacklists (Users / Guilds) ---
    async def add_blacklist(self, target_id: int, target_type: str, reason: str, created_by: int) -> None:
        """Adds or updates a blacklist entry for a user or guild."""
        await self.pool.execute(
            """
            INSERT INTO bot_blacklists (target_id, target_type, reason, created_by, created_at)
            VALUES ($1, $2, $3, $4, NOW())
            ON CONFLICT (target_id, target_type)
            DO UPDATE SET reason = EXCLUDED.reason, created_by = EXCLUDED.created_by, created_at = NOW();
            """,
            target_id,
            target_type.lower(),
            reason or "Violation of bot rules / abuse",
            created_by,
        )

    async def remove_blacklist(self, target_id: int, target_type: str) -> bool:
        """Removes a blacklist entry for a user or guild. Returns True if removed."""
        res = await self.pool.execute(
            """
            DELETE FROM bot_blacklists
            WHERE target_id = $1 AND target_type = $2;
            """,
            target_id,
            target_type.lower(),
        )
        return "DELETE 1" in res

    async def load_all_blacklists(self) -> list[asyncpg.Record]:
        """Fetches all active blacklist entries."""
        return await self.pool.fetch(
            """
            SELECT target_id, target_type, reason, created_at, created_by
            FROM bot_blacklists
            ORDER BY created_at DESC;
            """
        )

