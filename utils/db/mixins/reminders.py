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
            "SELECT timezone FROM user_timezones WHERE user_id = $1",
            user_id,
        )
        return row["timezone"] if row and row["timezone"] else "UTC"

    async def set_user_timezone(self, user_id: int, timezone: str) -> None:
        """Set or update user's configured IANA timezone name."""
        await self.pool.execute(
            """
            INSERT INTO user_timezones (user_id, timezone, updated_at)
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

    # --- Topbot Voting & 12-Hour Reminders ---
    async def is_vote_recorded(self, user_id: int, voted_at: datetime) -> bool:
        """Checks if a vote for a user at a given timestamp was already recorded."""
        row = await self.pool.fetchrow(
            "SELECT 1 FROM topbot_votes WHERE user_id = $1 AND voted_at = $2",
            user_id,
            voted_at,
        )
        return row is not None

    async def record_topbot_vote(
        self,
        user_id: int,
        coins: int,
        is_weekend: bool,
        streak: int = 0,
        raw_payload: Optional[Dict[str, Any]] = None,
        voted_at: Optional[datetime] = None,
    ) -> Optional[Tuple[int, datetime, datetime]]:
        """
        Atomically awards coins to user, logs the vote, and schedules a one-shot 12-hour reminder.
        Returns (new_wallet_balance, voted_at_dt, remind_at_dt) or None if already recorded.
        """
        import json
        vote_dt = voted_at or datetime.now(timezone.utc)
        remind_dt = vote_dt + timedelta(hours=12)
        payload_json = json.dumps(raw_payload) if raw_payload else "{}"

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # 1. Log vote atomically with unique conflict guard
                vote_insert = await conn.fetchrow(
                    """
                    INSERT INTO topbot_votes (user_id, voted_at, coins_awarded, is_weekend, streak, raw_payload, created_at)
                    VALUES ($1, $2, $3, $4, $5, $6::jsonb, NOW())
                    ON CONFLICT (user_id, voted_at) DO NOTHING
                    RETURNING id;
                    """,
                    user_id,
                    vote_dt,
                    coins,
                    is_weekend,
                    streak,
                    payload_json,
                )
                if not vote_insert:
                    # Already recorded in database
                    return None

                # 2. Add coins to wallet
                row = await conn.fetchrow(
                    """
                    INSERT INTO user_economy (user_id, wallet, updated_at)
                    VALUES ($1, $2, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET wallet = user_economy.wallet + $2, updated_at = NOW()
                    RETURNING wallet;
                    """,
                    user_id,
                    coins,
                )
                new_bal = int(row["wallet"]) if row else coins

                # 3. Schedule / Reset one-shot 12-hour reminder
                await conn.execute(
                    """
                    INSERT INTO vote_reminders (user_id, voted_at, remind_at, status, updated_at)
                    VALUES ($1, $2, $3, 'pending', NOW())
                    ON CONFLICT (user_id) DO UPDATE
                    SET voted_at = EXCLUDED.voted_at,
                        remind_at = EXCLUDED.remind_at,
                        status = 'pending',
                        updated_at = NOW();
                    """,
                    user_id,
                    vote_dt,
                    remind_dt,
                )

                return new_bal, vote_dt, remind_dt

    async def get_user_vote_status(self, user_id: int) -> Dict[str, Any]:
        """
        Retrieves user's vote history status, cooldown expiry, total votes, and reminder setting.
        """
        # Fetch latest vote and total vote count
        vote_stats = await self.pool.fetchrow(
            """
            SELECT COUNT(*) as total_votes,
                   MAX(voted_at) as last_voted_at
            FROM topbot_votes
            WHERE user_id = $1;
            """,
            user_id,
        )

        reminder_setting = await self.get_user_vote_reminder_setting(user_id)

        last_voted_at = vote_stats["last_voted_at"] if vote_stats else None
        total_votes = int(vote_stats["total_votes"]) if vote_stats and vote_stats["total_votes"] else 0

        can_vote = True
        expires_at = None
        if last_voted_at:
            if isinstance(last_voted_at, datetime):
                # Normalize timezone
                last_dt = last_voted_at if last_voted_at.tzinfo else last_voted_at.replace(tzinfo=timezone.utc)
                now_utc = datetime.now(timezone.utc)
                diff = (now_utc - last_dt).total_seconds()
                if diff < 12 * 3600:
                    can_vote = False
                    expires_at = last_dt + timedelta(hours=12)

        return {
            "can_vote": can_vote,
            "last_voted_at": last_voted_at,
            "expires_at": expires_at,
            "total_votes": total_votes,
            "reminders_enabled": reminder_setting,
        }

    async def get_due_vote_reminders(self) -> List[asyncpg.Record]:
        """
        Fetches all pending vote reminders where remind_at <= NOW().
        """
        return await self.pool.fetch(
            """
            SELECT r.user_id, r.voted_at, r.remind_at,
                   COALESCE(s.vote_reminders, TRUE) as reminders_enabled
            FROM vote_reminders r
            LEFT JOIN user_settings s ON r.user_id = s.user_id
            WHERE r.status = 'pending' AND r.remind_at <= NOW();
            """
        )

    async def mark_vote_reminder_completed(self, user_id: int) -> None:
        """Marks a vote reminder as completed."""
        await self.pool.execute(
            """
            UPDATE vote_reminders
            SET status = 'completed', updated_at = NOW()
            WHERE user_id = $1;
            """,
            user_id,
        )

