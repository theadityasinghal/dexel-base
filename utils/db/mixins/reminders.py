import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class RemindersMixin:
    pool: Any

    # --- Timezone & Reminder System (Supabase) ---
    async def get_user_timezone(self, user_id: int) -> str:
        """Fetch user's configured IANA timezone name, defaulting to 'UTC'."""
        row = await self.pool.fetchrow(
            "SELECT timezone FROM user_settings WHERE user_id = $1",
            user_id,
        )
        return row["timezone"] if row and row["timezone"] else "UTC"

    async def set_user_timezone(self, user_id: int, timezone: str) -> None:
        """Set or update user's configured IANA timezone name."""
        await self.pool.execute(
            """
            INSERT INTO user_settings (user_id, timezone, updated_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT (user_id)
            DO UPDATE SET timezone = EXCLUDED.timezone, updated_at = NOW()
            """,
            user_id,
            timezone,
        )

    async def create_reminder(
        self,
        user_id: int,
        guild_id: Optional[int],
        channel_id: Optional[int],
        message: str,
        ends_at: datetime,
        recurrence: Optional[str] = None,
        category: str = "general",
    ) -> int:
        """Create a new reminder and return its generated ID."""
        row = await self.pool.fetchrow(
            """
            INSERT INTO reminders (user_id, guild_id, channel_id, message, ends_at, recurrence, category, status, created_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, 'active', NOW())
            RETURNING reminder_id
            """,
            user_id,
            guild_id,
            channel_id,
            message,
            ends_at,
            recurrence,
            category.lower(),
        )
        return row["reminder_id"] if row else 0

    async def get_active_reminders_due(self, now: Optional[datetime] = None) -> List[asyncpg.Record]:
        """Fetch all active reminders that have passed their ends_at time."""
        if now is None:
            now = datetime.now(timezone.utc)
        return await self.pool.fetch(
            """
            SELECT reminder_id, user_id, guild_id, channel_id, message, ends_at, recurrence, category, created_at
            FROM reminders
            WHERE status = 'active' AND ends_at <= $1
            ORDER BY ends_at ASC
            LIMIT 100
            """,
            now,
        )

    async def get_active_reminder_count(self, user_id: int) -> int:
        """Count how many active reminders a user currently has."""
        row = await self.pool.fetchrow(
            "SELECT COUNT(*) as count FROM reminders WHERE user_id = $1 AND status = 'active'",
            user_id,
        )
        return int(row["count"]) if row else 0

    async def get_reminders_by_user(
        self,
        user_id: int,
        status: Optional[str] = None,
        limit: int = 5,
        offset: int = 0,
    ) -> List[asyncpg.Record]:
        """Fetch a paginated list of reminders for a given user with optional status filtering."""
        if status:
            query = """
                SELECT reminder_id, user_id, guild_id, channel_id, message, ends_at, recurrence, category, status, created_at
                FROM reminders
                WHERE user_id = $1 AND status = $2
                ORDER BY ends_at ASC, reminder_id DESC
                LIMIT $3 OFFSET $4
            """
            return await self.pool.fetch(query, user_id, status, limit, offset)
        else:
            query = """
                SELECT reminder_id, user_id, guild_id, channel_id, message, ends_at, recurrence, category, status, created_at
                FROM reminders
                WHERE user_id = $1
                ORDER BY ends_at ASC, reminder_id DESC
                LIMIT $2 OFFSET $3
            """
            return await self.pool.fetch(query, user_id, limit, offset)

    async def get_total_reminders_count_by_user(
        self,
        user_id: int,
        status: Optional[str] = None,
    ) -> int:
        """Count total reminders matching filters for pagination math."""
        if status:
            query = "SELECT COUNT(*) as count FROM reminders WHERE user_id = $1 AND status = $2"
            row = await self.pool.fetchrow(query, user_id, status)
        else:
            query = "SELECT COUNT(*) as count FROM reminders WHERE user_id = $1"
            row = await self.pool.fetchrow(query, user_id)
        return int(row["count"]) if row else 0

    async def get_reminder(self, reminder_id: int) -> Optional[asyncpg.Record]:
        """Fetch a single reminder record by its primary key ID."""
        return await self.pool.fetchrow(
            """
            SELECT reminder_id, user_id, guild_id, channel_id, message, ends_at, recurrence, category, status, created_at
            FROM reminders
            WHERE reminder_id = $1
            """,
            reminder_id,
        )

    async def update_reminder_status(self, reminder_id: int, status: str) -> None:
        """Update the status of a reminder (e.g. 'completed', 'canceled', 'active')."""
        await self.pool.execute(
            "UPDATE reminders SET status = $2 WHERE reminder_id = $1",
            reminder_id,
            status,
        )

    async def reschedule_reminder(self, reminder_id: int, new_ends_at: datetime, new_status: str = "active") -> None:
        """Reschedule a reminder to a new ends_at timestamp and set its status."""
        await self.pool.execute(
            "UPDATE reminders SET ends_at = $2, status = $3 WHERE reminder_id = $1",
            reminder_id,
            new_ends_at,
            new_status,
        )

    async def delete_reminder(self, reminder_id: int, user_id: Optional[int] = None) -> bool:
        """Delete or cancel a reminder. If user_id is provided, only cancels if owned by user."""
        if user_id is not None:
            res = await self.pool.execute(
                "UPDATE reminders SET status = 'canceled' WHERE reminder_id = $1 AND user_id = $2",
                reminder_id,
                user_id,
            )
            return res == "UPDATE 1"
        else:
            res = await self.pool.execute(
                "UPDATE reminders SET status = 'canceled' WHERE reminder_id = $1",
                reminder_id,
            )
            return res == "UPDATE 1"


