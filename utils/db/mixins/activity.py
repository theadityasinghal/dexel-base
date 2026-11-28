import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

SCALAR_MULTIPLIERS = ("base", "text", "voice")

logger = logging.getLogger("dexel.db")


class ActivityMixin:
    pool: Any

    # --- Activity Tracking (Supabase) ---
    # Settings (guild_activity_settings) go through get_module_config("activity") / update_module_config.
    async def add_activity_role_tier(self, guild_id: int, role_id: int, points: int) -> None:
        await self.pool.execute(
            """
            INSERT INTO activity_role_tiers (guild_id, role_id, required_points)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, role_id) DO UPDATE SET required_points = EXCLUDED.required_points
            """,
            guild_id,
            role_id,
            points,
        )

    async def remove_activity_role_tier(self, guild_id: int, role_id: int) -> None:
        await self.pool.execute(
            "DELETE FROM activity_role_tiers WHERE guild_id = $1 AND role_id = $2",
            guild_id,
            role_id,
        )

    async def add_activity_blacklist(self, guild_id: int, target_id: int, blacklist_type: str) -> None:
        await self.pool.execute(
            """
            INSERT INTO activity_blacklists (guild_id, target_id, blacklist_type)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, target_id, blacklist_type) DO NOTHING
            """,
            guild_id,
            target_id,
            blacklist_type,
        )

    async def remove_activity_blacklist(self, guild_id: int, target_id: int, blacklist_type: str) -> None:
        await self.pool.execute(
            "DELETE FROM activity_blacklists WHERE guild_id = $1 AND target_id = $2 AND blacklist_type = $3",
            guild_id,
            target_id,
            blacklist_type,
        )

    async def flush_activity_data(
        self,
        raw_records: Optional[list] = None,
        hourly_counts: Optional[list] = None,
        daily_counts: Optional[list] = None,
        monthly_counts: Optional[list] = None,
    ) -> None:
        """Batch update activity rollup counts in database with safe chunking (raw events aggregated in memory)."""
        CHUNK_SIZE = 2000

        async def _exec_chunked(conn, query: str, items: list) -> None:
            for i in range(0, len(items), CHUNK_SIZE):
                await conn.executemany(query, items[i:i + CHUNK_SIZE])

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                if hourly_counts:
                    query_h = (
                        """
                        INSERT INTO user_activity_hourly (guild_id, user_id, source, hour, points, count)
                        VALUES ($1, $2, $3, $4, $5, $6)
                        ON CONFLICT (guild_id, user_id, hour, source)
                        DO UPDATE SET points = user_activity_hourly.points + EXCLUDED.points,
                                      count = user_activity_hourly.count + EXCLUDED.count
                        """
                        if len(hourly_counts[0]) >= 6
                        else """
                        INSERT INTO user_activity_hourly (guild_id, user_id, source, hour, points)
                        VALUES ($1, $2, $3, $4, $5)
                        ON CONFLICT (guild_id, user_id, hour, source)
                        DO UPDATE SET points = user_activity_hourly.points + EXCLUDED.points
                        """
                    )
                    await _exec_chunked(conn, query_h, hourly_counts)
                if daily_counts:
                    query_d = (
                        """
                        INSERT INTO user_activity_daily (guild_id, user_id, source, day, points, count)
                        VALUES ($1, $2, $3, $4, $5, $6)
                        ON CONFLICT (guild_id, user_id, day, source)
                        DO UPDATE SET points = user_activity_daily.points + EXCLUDED.points,
                                      count = user_activity_daily.count + EXCLUDED.count
                        """
                        if len(daily_counts[0]) >= 6
                        else """
                        INSERT INTO user_activity_daily (guild_id, user_id, source, day, points)
                        VALUES ($1, $2, $3, $4, $5)
                        ON CONFLICT (guild_id, user_id, day, source)
                        DO UPDATE SET points = user_activity_daily.points + EXCLUDED.points
                        """
                    )
                    await _exec_chunked(conn, query_d, daily_counts)
                if monthly_counts:
                    query_m = (
                        """
                        INSERT INTO user_activity_monthly (guild_id, user_id, source, month, points, count)
                        VALUES ($1, $2, $3, $4, $5, $6)
                        ON CONFLICT (guild_id, user_id, month, source)
                        DO UPDATE SET points = user_activity_monthly.points + EXCLUDED.points,
                                      count = user_activity_monthly.count + EXCLUDED.count
                        """
                        if len(monthly_counts[0]) >= 6
                        else """
                        INSERT INTO user_activity_monthly (guild_id, user_id, source, month, points)
                        VALUES ($1, $2, $3, $4, $5)
                        ON CONFLICT (guild_id, user_id, month, source)
                        DO UPDATE SET points = user_activity_monthly.points + EXCLUDED.points
                        """
                    )
                    await _exec_chunked(conn, query_m, monthly_counts)

    async def cleanup_activity_hourly(self, days: int = 30) -> int:
        """Purge hourly activity rollups older than the retention threshold (defaults to 30 days)."""
        try:
            res = await self.pool.execute(
                "DELETE FROM user_activity_hourly WHERE hour < NOW() - make_interval(days => $1)",
                days,
            )
            parts = res.split()
            return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        except Exception as e:
            logger.error(f"Failed to clean up hourly activity rollups: {e}")
            return 0

    async def cleanup_activity_daily(self, days: int = 180) -> int:
        """Purge daily activity rollups older than the retention threshold (defaults to 180 days)."""
        try:
            res = await self.pool.execute(
                "DELETE FROM user_activity_daily WHERE day < CURRENT_DATE - make_interval(days => $1)",
                days,
            )
            parts = res.split()
            return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        except Exception as e:
            logger.error(f"Failed to clean up daily activity rollups: {e}")
            return 0

    async def load_activity_hourly_rollups(self, days: int = 15, guild_id: Optional[int] = None) -> list[asyncpg.Record]:
        """Hourly rollups for servers with Activity on (or one server), last `days` days."""
        return await self.pool.fetch(
            """
            SELECT guild_id, user_id, source, hour, points, count
            FROM user_activity_hourly
            WHERE hour >= NOW() - make_interval(days => $1)
              AND ($2::bigint IS NULL OR guild_id = $2)
              AND ($2::bigint IS NOT NULL OR guild_id IN
                   (SELECT guild_id FROM guild_gates WHERE (config_gates->>'activity')::boolean))
            """,
            days, guild_id,
        )

    async def load_activity_daily_rollups(self, days: int = 365, guild_id: Optional[int] = None) -> list[asyncpg.Record]:
        """Daily rollups for servers with Activity on (or one server): today and the `days` full days before."""
        return await self.pool.fetch(
            """
            SELECT guild_id, user_id, source, day, points, count
            FROM user_activity_daily
            WHERE day >= (NOW() AT TIME ZONE 'UTC')::date - $1::int
              AND ($2::bigint IS NULL OR guild_id = $2)
              AND ($2::bigint IS NOT NULL OR guild_id IN
                   (SELECT guild_id FROM guild_gates WHERE (config_gates->>'activity')::boolean))
            """,
            days, guild_id,
        )

    async def load_all_guild_activity_settings(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """
            SELECT s.guild_id, COALESCE((g.config_gates->>'activity')::boolean, FALSE) AS enabled,
                   s.activity_window_days, s.remove_old_roles, s.notify_dm, s.notify_dedicated_channel,
                   s.notify_current_channel, s.dedicated_channel_id, s.role_gain_message
            FROM guild_activity_settings s
            LEFT JOIN guild_gates g ON g.guild_id = s.guild_id
            """
        )

    async def load_all_activity_role_tiers(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT guild_id, role_id, required_points FROM activity_role_tiers")

    async def get_guild_activity_role_tiers(self, guild_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT role_id, required_points FROM activity_role_tiers WHERE guild_id = $1 ORDER BY required_points ASC",
            guild_id,
        )

    async def load_all_activity_blacklists(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT guild_id, target_id, blacklist_type FROM activity_blacklists")

    async def get_guild_activity_blacklists(self, guild_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT target_id, blacklist_type FROM activity_blacklists WHERE guild_id = $1",
            guild_id,
        )

    # --- User Settings & Activity Multipliers ---
    async def get_user_notification_settings(self, user_id: int) -> Dict[str, bool]:
        """Fetch all notification toggles for a user with default True values."""
        row = await self.pool.fetchrow(
            "SELECT activity_notifications, reward_notifications FROM user_settings WHERE user_id = $1",
            user_id,
        )
        if not row:
            return {"activity_notifications": True, "reward_notifications": True}
        act = row["activity_notifications"] if row["activity_notifications"] is not None else True
        rew = row["reward_notifications"] if row["reward_notifications"] is not None else True
        return {"activity_notifications": bool(act), "reward_notifications": bool(rew)}

    async def get_user_notification_setting(self, user_id: int) -> bool:
        """Fetch activity notification toggle (backwards compatible)."""
        row = await self.pool.fetchrow(
            "SELECT activity_notifications FROM user_settings WHERE user_id = $1",
            user_id,
        )
        return bool(row["activity_notifications"]) if row and row["activity_notifications"] is not None else True

    async def set_user_notification_setting(self, user_id: int, enabled: bool) -> None:
        """Update activity notification toggle."""
        await self.pool.execute(
            """
            INSERT INTO user_settings (user_id, activity_notifications)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET activity_notifications = EXCLUDED.activity_notifications
            """,
            user_id,
            enabled,
        )

    async def get_user_reward_notification_setting(self, user_id: int) -> bool:
        """Fetch daily reward / inbox ephemeral notification toggle."""
        row = await self.pool.fetchrow(
            "SELECT reward_notifications FROM user_settings WHERE user_id = $1",
            user_id,
        )
        return bool(row["reward_notifications"]) if row and row["reward_notifications"] is not None else True

    async def set_user_reward_notification_setting(self, user_id: int, enabled: bool) -> None:
        """Update daily reward / inbox ephemeral notification toggle."""
        await self.pool.execute(
            """
            INSERT INTO user_settings (user_id, reward_notifications)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET reward_notifications = EXCLUDED.reward_notifications
            """,
            user_id,
            enabled,
        )

    # --- User Email Subscribers & Preferences ---
    async def record_user_subscriber(self, user_id: int, email: str, marketing_opt_in: bool = True) -> None:
        """Record or update a user email subscriber and their marketing preferences."""
        await self.pool.execute(
            """
            INSERT INTO user_subscribers (user_id, email, marketing_opt_in, subscribed_at, updated_at)
            VALUES ($1, $2, $3, NOW(), NOW())
            ON CONFLICT (user_id) DO UPDATE SET
                email = EXCLUDED.email,
                marketing_opt_in = EXCLUDED.marketing_opt_in,
                updated_at = NOW();
            """,
            user_id,
            email,
            marketing_opt_in,
        )

    async def get_user_subscriber(self, user_id: int) -> Optional[Dict[str, Any]]:
        """Fetch subscriber details for a given user ID."""
        row = await self.pool.fetchrow(
            "SELECT user_id, email, marketing_opt_in, subscribed_at, updated_at FROM user_subscribers WHERE user_id = $1;",
            user_id,
        )
        if not row:
            return None
        return {
            "user_id": str(row["user_id"]),
            "email": row["email"],
            "marketing_opt_in": bool(row["marketing_opt_in"]),
            "subscribed_at": row["subscribed_at"].isoformat() if row["subscribed_at"] else None,
            "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
        }

    async def add_activity_multiplier(self, guild_id: int, target_id: int, mult_type: str, multiplier: float) -> None:
        # Server-wide multipliers (base / text / voice) have no target: always stored as target 0, so the primary key
        # keeps exactly one row per type (two different ids used to create two rows that flipped after a restart).
        if mult_type in SCALAR_MULTIPLIERS:
            target_id = 0
        await self.pool.execute(
            """
            INSERT INTO activity_multipliers (guild_id, target_id, multiplier_type, multiplier)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (guild_id, target_id, multiplier_type) DO UPDATE SET multiplier = EXCLUDED.multiplier
            """,
            guild_id,
            target_id,
            mult_type,
            multiplier,
        )

    async def remove_activity_multiplier(self, guild_id: int, target_id: int, mult_type: str) -> None:
        if mult_type in SCALAR_MULTIPLIERS:
            target_id = 0
        await self.pool.execute(
            "DELETE FROM activity_multipliers WHERE guild_id = $1 AND target_id = $2 AND multiplier_type = $3",
            guild_id,
            target_id,
            mult_type,
        )

    async def load_all_activity_multipliers(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT guild_id, target_id, multiplier_type, multiplier FROM activity_multipliers")

    async def get_guild_activity_multipliers(self, guild_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT target_id, multiplier_type, multiplier FROM activity_multipliers WHERE guild_id = $1",
            guild_id,
        )

