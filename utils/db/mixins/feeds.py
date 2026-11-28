import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")

_FEED_COLUMNS = """id, guild_id, channel_id, feed_type, source_id, ping_role_id,
                   custom_message, flair_filter, use_webhook, total_posts_delivered,
                   enabled, last_error, consecutive_errors, last_delivered_at,
                   created_at, updated_at"""

# Columns the API/bot may modify through update_feed_subscription (guards the dynamic SQL).
_FEED_UPDATABLE_FIELDS = frozenset(
    {"channel_id", "ping_role_id", "custom_message", "flair_filter", "use_webhook", "enabled", "source_id"}
)


def normalize_feed_source(feed_type: str, source_id: str) -> Tuple[str, str]:
    """Returns the canonical (feed_type, source_id) pair stored in the database."""
    feed_type_clean = feed_type.strip().lower()
    if feed_type_clean == "github":
        feed_type_clean = "github_repo"
    if feed_type_clean == "reddit":
        clean_source = source_id.strip().lower().removeprefix("r/").removeprefix("/")
    elif feed_type_clean == "github_user":
        clean_source = source_id.strip().removeprefix("@")
    else:
        clean_source = source_id.strip()
    return feed_type_clean, clean_source


class FeedsMixin:
    pool: Any

    # --- Feeds System (Reddit, etc.) ---
    async def get_guild_feed_subscriptions(self, guild_id: int) -> List[asyncpg.Record]:
        """Fetches all feed subscriptions for a specific guild."""
        return await self.pool.fetch(
            f"""
            SELECT {_FEED_COLUMNS}
            FROM feed_subscriptions
            WHERE guild_id = $1
            ORDER BY created_at ASC, id ASC;
            """,
            guild_id,
        )

    async def get_feed_subscription(self, feed_id: int) -> Optional[asyncpg.Record]:
        """Fetches a single feed subscription by ID."""
        return await self.pool.fetchrow(
            f"""
            SELECT {_FEED_COLUMNS}
            FROM feed_subscriptions
            WHERE id = $1;
            """,
            feed_id,
        )

    async def get_guild_feed_count(self, guild_id: int) -> int:
        """Returns the total number of feed subscriptions (active and paused) for a guild."""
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
        feed_type_clean, clean_source = normalize_feed_source(feed_type, source_id)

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

    async def create_feed_subscription_checked(
        self,
        guild_id: int,
        max_feeds: int,
        channel_id: int,
        feed_type: str,
        source_id: str,
        ping_role_id: Optional[int] = None,
        custom_message: Optional[str] = None,
        flair_filter: Optional[str] = None,
        use_webhook: bool = False,
    ) -> Tuple[str, Optional[int]]:
        """
        Atomically enforces the guild's quota and rejects duplicates before inserting.
        A per-guild advisory lock serializes concurrent creates so the quota cannot be exceeded.
        Returns ("ok", feed_id), ("quota", None) or ("duplicate", existing_feed_id).
        """
        feed_type_clean, clean_source = normalize_feed_source(feed_type, source_id)
        same_kind = ("github", "github_repo") if feed_type_clean == "github_repo" else (feed_type_clean,)

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1);", guild_id)

                existing = await conn.fetchrow(
                    """
                    SELECT id FROM feed_subscriptions
                    WHERE guild_id = $1 AND channel_id = $2
                      AND feed_type = ANY($3::varchar[]) AND LOWER(source_id) = LOWER($4)
                    LIMIT 1;
                    """,
                    guild_id,
                    channel_id,
                    list(same_kind),
                    clean_source,
                )
                if existing:
                    return "duplicate", existing["id"]

                count_row = await conn.fetchrow(
                    "SELECT COUNT(*) AS count FROM feed_subscriptions WHERE guild_id = $1;", guild_id
                )
                if (count_row["count"] if count_row else 0) >= max_feeds:
                    return "quota", None

                row = await conn.fetchrow(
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
                return "ok", row["id"]

    async def update_feed_subscription(self, feed_id: int, guild_id: Optional[int] = None, **kwargs: Any) -> bool:
        """
        Dynamically updates allow-listed fields for a feed subscription with optional guild isolation.
        Returns True when a row was updated, False when no matching feed exists.
        """
        kwargs = {k: v for k, v in kwargs.items() if k in _FEED_UPDATABLE_FIELDS}
        if not kwargs:
            return False

        set_clauses = []
        values = []
        for i, (key, value) in enumerate(kwargs.items(), start=1):
            if key == "source_id" and isinstance(value, str):
                value = value.strip().removeprefix("r/").removeprefix("/")
            elif key in ("flair_filter", "custom_message") and isinstance(value, str):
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
        res = await self.pool.execute(query, *values)
        return str(res).endswith(" 1")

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
                        last_delivered_at = NOW(),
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
