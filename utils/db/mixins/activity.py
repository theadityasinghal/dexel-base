import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class ActivityMixin:
    pool: Any

    # --- Activity Tracking (Supabase) ---
    async def set_activity_window_days(self, guild_id: int, days: int) -> None:
        await self.pool.execute(
            """
            INSERT INTO guild_activity_settings (guild_id, activity_window_days)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET activity_window_days = EXCLUDED.activity_window_days
            """,
            guild_id,
            days,
        )

    async def set_remove_old_roles(self, guild_id: int, remove: bool) -> None:
        await self.pool.execute(
            """
            INSERT INTO guild_activity_settings (guild_id, remove_old_roles)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET remove_old_roles = EXCLUDED.remove_old_roles
            """,
            guild_id,
            remove,
        )

    async def set_activity_notify_dm(self, guild_id: int, enabled: bool) -> None:
        await self.pool.execute(
            """
            INSERT INTO guild_activity_settings (guild_id, notify_dm)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET notify_dm = EXCLUDED.notify_dm
            """,
            guild_id,
            enabled,
        )

    async def set_activity_notify_dedicated_channel(self, guild_id: int, enabled: bool) -> None:
        await self.pool.execute(
            """
            INSERT INTO guild_activity_settings (guild_id, notify_dedicated_channel)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET notify_dedicated_channel = EXCLUDED.notify_dedicated_channel
            """,
            guild_id,
            enabled,
        )

    async def set_activity_notify_current_channel(self, guild_id: int, enabled: bool) -> None:
        await self.pool.execute(
            """
            INSERT INTO guild_activity_settings (guild_id, notify_current_channel)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET notify_current_channel = EXCLUDED.notify_current_channel
            """,
            guild_id,
            enabled,
        )

    async def set_activity_dedicated_channel_id(self, guild_id: int, channel_id: Optional[int]) -> None:
        await self.pool.execute(
            """
            INSERT INTO guild_activity_settings (guild_id, dedicated_channel_id)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET dedicated_channel_id = EXCLUDED.dedicated_channel_id
            """,
            guild_id,
            channel_id,
        )

    async def set_activity_role_gain_message(self, guild_id: int, message: str) -> None:
        await self.pool.execute(
            """
            INSERT INTO guild_activity_settings (guild_id, role_gain_message)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET role_gain_message = EXCLUDED.role_gain_message
            """,
            guild_id,
            message,
        )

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
        raw_records: list[tuple[int, int, Optional[int], str, Any]],
        hourly_counts: list[tuple[int, int, str, Any, float]],
        daily_counts: list[tuple[int, int, str, Any, float]],
        monthly_counts: list[tuple[int, int, str, Any, float]],
    ) -> None:
        """Batch insert raw points and update rollup counts in database with safe chunking."""
        CHUNK_SIZE = 2000

        async def _exec_chunked(conn, query: str, items: list) -> None:
            for i in range(0, len(items), CHUNK_SIZE):
                await conn.executemany(query, items[i:i + CHUNK_SIZE])

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                if raw_records:
                    await _exec_chunked(
                        conn,
                        """
                        INSERT INTO user_activity_raw (user_id, guild_id, channel_id, source, timestamp)
                        VALUES ($1, $2, $3, $4, $5)
                        """,
                        raw_records,
                    )
                if hourly_counts:
                    await _exec_chunked(
                        conn,
                        """
                        INSERT INTO user_activity_hourly (guild_id, user_id, source, hour, points)
                        VALUES ($1, $2, $3, $4, $5)
                        ON CONFLICT (guild_id, user_id, hour, source)
                        DO UPDATE SET points = user_activity_hourly.points + EXCLUDED.points
                        """,
                        hourly_counts,
                    )
                if daily_counts:
                    await _exec_chunked(
                        conn,
                        """
                        INSERT INTO user_activity_daily (guild_id, user_id, source, day, points)
                        VALUES ($1, $2, $3, $4, $5)
                        ON CONFLICT (guild_id, user_id, day, source)
                        DO UPDATE SET points = user_activity_daily.points + EXCLUDED.points
                        """,
                        daily_counts,
                    )
                if monthly_counts:
                    await _exec_chunked(
                        conn,
                        """
                        INSERT INTO user_activity_monthly (guild_id, user_id, source, month, points)
                        VALUES ($1, $2, $3, $4, $5)
                        ON CONFLICT (guild_id, user_id, month, source)
                        DO UPDATE SET points = user_activity_monthly.points + EXCLUDED.points
                        """,
                        monthly_counts,
                    )

    async def load_activity_hourly_rollups(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """
            SELECT guild_id, user_id, source, hour, points
            FROM user_activity_hourly
            WHERE hour >= NOW() - INTERVAL '15 days'
            """
        )

    async def load_activity_daily_rollups(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """
            SELECT guild_id, user_id, source, day, points
            FROM user_activity_daily
            WHERE day >= CURRENT_DATE - INTERVAL '720 days'
            """
        )

    async def load_activity_monthly_rollups(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT guild_id, user_id, source, month, points FROM user_activity_monthly"
        )

    async def load_all_guild_activity_settings(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT guild_id, activity_window_days, remove_old_roles, notify_dm, notify_dedicated_channel, notify_current_channel, dedicated_channel_id, role_gain_message FROM guild_activity_settings"
        )

    async def get_guild_activity_settings(self, guild_id: int) -> Dict[str, Any]:
        row = await self.pool.fetchrow(
            """
            SELECT activity_window_days, remove_old_roles, notify_dm, notify_dedicated_channel, notify_current_channel, dedicated_channel_id, role_gain_message
            FROM guild_activity_settings WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {
                "activity_window_days": 7,
                "remove_old_roles": False,
                "notify_dm": True,
                "notify_dedicated_channel": False,
                "notify_current_channel": False,
                "dedicated_channel_id": None,
                "role_gain_message": "{user} reached the **{role}** activity tier with **{points}** points!",
            }
        return {
            "activity_window_days": row["activity_window_days"] or 7,
            "remove_old_roles": bool(row["remove_old_roles"]),
            "notify_dm": row["notify_dm"] if row["notify_dm"] is not None else True,
            "notify_dedicated_channel": bool(row["notify_dedicated_channel"]),
            "notify_current_channel": bool(row["notify_current_channel"]),
            "dedicated_channel_id": row["dedicated_channel_id"],
            "role_gain_message": row["role_gain_message"] or "{user} reached the **{role}** activity tier with **{points}** points!",
        }

    async def load_all_activity_role_tiers(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT guild_id, role_id, required_points FROM activity_role_tiers")

    async def get_guild_activity_role_tiers(self, guild_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT role_id, required_points FROM activity_role_tiers WHERE guild_id = $1 ORDER BY required_points ASC",
            guild_id,
        )

    async def load_all_activity_blacklists(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT guild_id, target_id, blacklist_type FROM activity_blacklists")

    # --- User Settings & Activity Multipliers ---
    async def get_user_notification_settings(self, user_id: int) -> Dict[str, bool]:
        """Fetch all notification toggles for a user with default True values."""
        row = await self.pool.fetchrow(
            "SELECT activity_notifications, reward_notifications, vote_reminders FROM user_settings WHERE user_id = $1",
            user_id,
        )
        if not row:
            return {"activity_notifications": True, "reward_notifications": True, "vote_reminders": True}
        act = row["activity_notifications"] if row["activity_notifications"] is not None else True
        rew = row["reward_notifications"] if row["reward_notifications"] is not None else True
        vote = row["vote_reminders"] if row["vote_reminders"] is not None else True
        return {
            "activity_notifications": bool(act),
            "reward_notifications": bool(rew),
            "vote_reminders": bool(vote),
        }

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

    async def get_user_vote_reminder_setting(self, user_id: int) -> bool:
        """Fetch vote reminder notification toggle."""
        row = await self.pool.fetchrow(
            "SELECT vote_reminders FROM user_settings WHERE user_id = $1",
            user_id,
        )
        return bool(row["vote_reminders"]) if row and row["vote_reminders"] is not None else True

    async def set_user_vote_reminder_setting(self, user_id: int, enabled: bool) -> None:
        """Update vote reminder notification toggle."""
        await self.pool.execute(
            """
            INSERT INTO user_settings (user_id, vote_reminders)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET vote_reminders = EXCLUDED.vote_reminders
            """,
            user_id,
            enabled,
        )

    # --- User Legal Agreements (Terms of Service & Privacy Policy) ---
    async def has_accepted_terms(self, user_id: int) -> bool:
        """Check if a user has accepted the Terms of Service and Privacy Policy."""
        row = await self.pool.fetchrow(
            "SELECT 1 FROM user_agreements WHERE user_id = $1;",
            user_id,
        )
        return row is not None

    async def record_terms_acceptance(self, user_id: int) -> None:
        """Record that a user has accepted the Terms of Service and Privacy Policy."""
        await self.pool.execute(
            """
            INSERT INTO user_agreements (user_id, accepted_at)
            VALUES ($1, NOW())
            ON CONFLICT (user_id) DO UPDATE SET accepted_at = COALESCE(user_agreements.accepted_at, EXCLUDED.accepted_at, NOW());
            """,
            user_id,
        )

    async def get_terms_acceptance_time(self, user_id: int) -> Optional[datetime]:
        """Fetch the timestamp when a user accepted the Terms of Service and Privacy Policy."""
        row = await self.pool.fetchrow(
            "SELECT accepted_at FROM user_agreements WHERE user_id = $1;",
            user_id,
        )
        return row["accepted_at"] if row and row.get("accepted_at") else None

    async def load_all_accepted_terms_users(self) -> set[int]:
        """Load all user IDs who have accepted the Terms of Service and Privacy Policy."""
        rows = await self.pool.fetch("SELECT user_id FROM user_agreements;")
        return {int(row["user_id"]) for row in rows}

    async def add_activity_multiplier(self, guild_id: int, target_id: int, mult_type: str, multiplier: float) -> None:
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

    async def load_all_activity_multipliers(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT guild_id, target_id, multiplier_type, multiplier FROM activity_multipliers")

