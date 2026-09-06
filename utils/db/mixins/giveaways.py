import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class GiveawaysMixin:
    pool: Any

    # --- Giveaway Repository Methods ---
    async def create_giveaway(
        self,
        guild_id: int,
        channel_id: int,
        host_id: int,
        prize: str,
        winner_count: int,
        ends_at: Any,
        max_participants: Optional[int] = None,
        min_points: int = 0,
        required_role_id: Optional[int] = None,
        blocked_role_id: Optional[int] = None,
        min_account_age: int = 0,
        min_server_age: int = 0,
        ticket_multipliers: Optional[Dict[str, int]] = None,
        custom_rules: Optional[List[str]] = None,
        claim_info: Optional[str] = None,
        giveaway_type: str = "standard",
        decision_deadline: Optional[datetime] = None,
        decision_duration_seconds: int = 86400,
        color: Optional[int] = None,
    ) -> int:
        mult_json = json.dumps(ticket_multipliers or {})
        rules_json = json.dumps(custom_rules or [])
        row = await self.pool.fetchrow(
            """
            INSERT INTO giveaways (
                guild_id, channel_id, host_id, prize, winner_count, ends_at,
                max_participants, min_points, required_role_id, blocked_role_id,
                min_account_age, min_server_age, ticket_multipliers, custom_rules, claim_info,
                giveaway_type, decision_deadline, decision_duration_seconds, color
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::jsonb, $14::jsonb, $15, $16, $17, $18, $19)
            RETURNING giveaway_id
            """,
            guild_id,
            channel_id,
            host_id,
            prize,
            winner_count,
            ends_at,
            max_participants,
            min_points,
            required_role_id,
            blocked_role_id,
            min_account_age,
            min_server_age,
            mult_json,
            rules_json,
            claim_info,
            giveaway_type,
            decision_deadline,
            decision_duration_seconds,
            color,
        )
        return row["giveaway_id"]

    async def update_giveaway_message_id(self, giveaway_id: int, message_id: int) -> None:
        await self.pool.execute(
            "UPDATE giveaways SET message_id = $2 WHERE giveaway_id = $1",
            giveaway_id,
            message_id,
        )

    async def edit_giveaway(
        self,
        giveaway_id: int,
        prize: Optional[str] = None,
        winner_count: Optional[int] = None,
        ends_at: Optional[datetime] = None,
        max_participants: Optional[int] = None,
        claim_info: Optional[str] = None,
        clear_max_participants: bool = False,
    ) -> None:
        updates = []
        params = [giveaway_id]

        if prize is not None:
            params.append(prize)
            updates.append(f"prize = ${len(params)}")
        if winner_count is not None:
            params.append(winner_count)
            updates.append(f"winner_count = ${len(params)}")
        if ends_at is not None:
            params.append(ends_at)
            updates.append(f"ends_at = ${len(params)}")
        if clear_max_participants:
            updates.append("max_participants = NULL")
        elif max_participants is not None:
            params.append(max_participants)
            updates.append(f"max_participants = ${len(params)}")
        if claim_info is not None:
            params.append(claim_info)
            updates.append(f"claim_info = ${len(params)}")

        if updates:
            query = f"UPDATE giveaways SET {', '.join(updates)} WHERE giveaway_id = $1"
            await self.pool.execute(query, *params)

    async def pause_giveaway(self, giveaway_id: int, paused_at: datetime) -> None:
        await self.pool.execute(
            "UPDATE giveaways SET status = 'paused', paused_at = $2 WHERE giveaway_id = $1",
            giveaway_id,
            paused_at,
        )

    async def resume_giveaway(self, giveaway_id: int, new_ends_at: datetime) -> None:
        await self.pool.execute(
            "UPDATE giveaways SET status = 'active', ends_at = $2, paused_at = NULL WHERE giveaway_id = $1",
            giveaway_id,
            new_ends_at,
        )

    async def get_giveaway(self, giveaway_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "SELECT * FROM giveaways WHERE giveaway_id = $1",
            giveaway_id,
        )

    async def get_active_giveaways(
        self,
        guild_id: Optional[int] = None,
        include_paused: bool = False,
        include_decision_pending: bool = False,
    ) -> list[asyncpg.Record]:
        status_list = ["'active'"]
        if include_paused:
            status_list.append("'paused'")
        if include_decision_pending:
            status_list.extend(["'decision_pending'", "'decision_expired'"])
        statuses = f"({', '.join(status_list)})"
        if guild_id:
            return await self.pool.fetch(
                f"SELECT * FROM giveaways WHERE guild_id = $1 AND status IN {statuses} ORDER BY ends_at ASC",
                guild_id,
            )
        return await self.pool.fetch(
            f"SELECT * FROM giveaways WHERE status IN {statuses} ORDER BY ends_at ASC"
        )

    async def end_giveaway(self, giveaway_id: int, status: str, winners: list[int]) -> None:
        winners_json = json.dumps(winners)
        await self.pool.execute(
            "UPDATE giveaways SET status = $2, winners = $3::jsonb WHERE giveaway_id = $1",
            giveaway_id,
            status,
            winners_json,
        )

    async def set_giveaway_decision_pending(
        self,
        giveaway_id: int,
        finalists: list[int],
        decision_deadline: datetime,
    ) -> None:
        winners_json = json.dumps(finalists)
        await self.pool.execute(
            """
            UPDATE giveaways
            SET status = 'decision_pending',
                winners = $2::jsonb,
                decision_deadline = $3,
                split_steal_data = '{}'::jsonb
            WHERE giveaway_id = $1
            """,
            giveaway_id,
            winners_json,
            decision_deadline,
        )

    async def set_giveaway_decision_expired(self, giveaway_id: int) -> None:
        await self.pool.execute(
            "UPDATE giveaways SET status = 'decision_expired' WHERE giveaway_id = $1",
            giveaway_id,
        )

    async def update_split_steal_decision(self, giveaway_id: int, user_id: int, decision: str) -> Optional[dict]:
        gaw = await self.get_giveaway(giveaway_id)
        if not gaw:
            return None
        data = gaw.get("split_steal_data") or {}
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                data = {}
        data[str(user_id)] = decision
        await self.pool.execute(
            "UPDATE giveaways SET split_steal_data = $2::jsonb WHERE giveaway_id = $1",
            giveaway_id,
            json.dumps(data),
        )
        return data

    async def get_pending_decision_giveaways(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT * FROM giveaways WHERE status = 'decision_pending' ORDER BY decision_deadline ASC"
        )

    async def add_giveaway_entry(self, giveaway_id: int, user_id: int, ticket_count: int = 1) -> None:
        await self.pool.execute(
            """
            INSERT INTO giveaway_entries (giveaway_id, user_id, ticket_count)
            VALUES ($1, $2, $3)
            ON CONFLICT (giveaway_id, user_id)
            DO UPDATE SET ticket_count = EXCLUDED.ticket_count
            """,
            giveaway_id,
            user_id,
            ticket_count,
        )

    async def remove_giveaway_entry(self, giveaway_id: int, user_id: int) -> bool:
        res = await self.pool.execute(
            "DELETE FROM giveaway_entries WHERE giveaway_id = $1 AND user_id = $2",
            giveaway_id,
            user_id,
        )
        return res != "DELETE 0"

    async def get_giveaway_entries(self, giveaway_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT user_id, ticket_count, entered_at FROM giveaway_entries WHERE giveaway_id = $1 ORDER BY entered_at ASC",
            giveaway_id,
        )

    async def get_user_giveaway_entry(self, giveaway_id: int, user_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "SELECT user_id, ticket_count, entered_at FROM giveaway_entries WHERE giveaway_id = $1 AND user_id = $2",
            giveaway_id,
            user_id,
        )

    async def get_giveaway_entry_count(self, giveaway_id: int) -> int:
        row = await self.pool.fetchrow(
            "SELECT COUNT(*) as cnt FROM giveaway_entries WHERE giveaway_id = $1",
            giveaway_id,
        )
        return row["cnt"] if row else 0

