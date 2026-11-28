from datetime import datetime
import json
import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

import asyncpg

logger = logging.getLogger("dexel.db")

# Giveaway lifecycle:
#   scheduled -> active                              (start time reached; nothing is posted before)
#   active <-> paused
#   active|paused -> concluding -> ended            (standard draw)
#   active|paused -> concluding -> decision_pending  (split or steal finalists drawn)
#   decision_pending -> resolving -> ended           (both chose, or the deadline passed)
#   scheduled|active|paused|decision_pending -> cancelled
# Every transition below is a conditional UPDATE ... WHERE status = ANY(expected) RETURNING *,
# so two callers racing on the same giveaway can never both win.
OPEN_STATUSES = ("active", "paused")
EDITABLE_STATUSES = ("scheduled", "active", "paused")
LIVE_STATUSES = ("active", "paused", "decision_pending")
CANCELLABLE_STATUSES = ("scheduled", "active", "paused", "decision_pending")


def _json_list(value: Any) -> list:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return []
    return value if isinstance(value, list) else []


def _json_dict(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return {}
    return value if isinstance(value, dict) else {}


class GiveawaysMixin:
    pool: Any

    # --- Creation & edits ---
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
        starts_at: Optional[datetime] = None,
        ping_role_id: Optional[int] = None,
    ) -> int:
        """A giveaway with a future `starts_at` is stored as 'scheduled' and posted when it starts."""
        status = "scheduled" if starts_at is not None else "active"
        row = await self.pool.fetchrow(
            """
            INSERT INTO giveaways (
                guild_id, channel_id, host_id, prize, winner_count, ends_at,
                max_participants, min_points, required_role_id, blocked_role_id,
                min_account_age, min_server_age, ticket_multipliers, custom_rules, claim_info,
                giveaway_type, decision_deadline, decision_duration_seconds, color,
                starts_at, ping_role_id, status
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::jsonb, $14::jsonb, $15, $16, $17, $18, $19,
                    $20, $21, $22)
            RETURNING giveaway_id
            """,
            guild_id, channel_id, host_id, prize, winner_count, ends_at,
            max_participants, min_points, required_role_id, blocked_role_id,
            min_account_age, min_server_age,
            json.dumps(ticket_multipliers or {}), json.dumps(custom_rules or []),
            claim_info, giveaway_type, decision_deadline, decision_duration_seconds, color,
            starts_at, ping_role_id, status,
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
        starts_at: Optional[datetime] = None,
        roles: Optional[Dict[str, Optional[int]]] = None,
        min_points: Optional[int] = None,
        min_account_age: Optional[int] = None,
        min_server_age: Optional[int] = None,
        ticket_multipliers: Optional[Dict[str, int]] = None,
        custom_rules: Optional[List[str]] = None,
    ) -> Optional[asyncpg.Record]:
        """Edits a scheduled, active or paused giveaway. Returns the updated row, or None if it is no longer
        editable. `roles` maps required_role_id / blocked_role_id / ping_role_id to a role ID or None (clear)."""
        updates = []
        params: List[Any] = [giveaway_id, list(EDITABLE_STATUSES)]

        def add(col: str, val: Any) -> None:
            params.append(val)
            updates.append(f"{col} = ${len(params)}")

        if prize is not None:
            add("prize", prize)
        if winner_count is not None:
            add("winner_count", winner_count)
        if ends_at is not None:
            add("ends_at", ends_at)
        if clear_max_participants:
            updates.append("max_participants = NULL")
        elif max_participants is not None:
            add("max_participants", max_participants)
        if claim_info is not None:
            add("claim_info", claim_info)
        if starts_at is not None:
            add("starts_at", starts_at)
        for col, value in (roles or {}).items():
            if col in ("required_role_id", "blocked_role_id", "ping_role_id"):
                if value is None:
                    updates.append(f"{col} = NULL")
                else:
                    add(col, int(value))
        if min_points is not None:
            add("min_points", min_points)
        if min_account_age is not None:
            add("min_account_age", min_account_age)
        if min_server_age is not None:
            add("min_server_age", min_server_age)
        if ticket_multipliers is not None:
            params.append(json.dumps(ticket_multipliers))
            updates.append(f"ticket_multipliers = ${len(params)}::jsonb")
        if custom_rules is not None:
            params.append(json.dumps(custom_rules))
            updates.append(f"custom_rules = ${len(params)}::jsonb")

        if not updates:
            return await self.get_giveaway(giveaway_id)
        return await self.pool.fetchrow(
            f"UPDATE giveaways SET {', '.join(updates)} WHERE giveaway_id = $1 AND status = ANY($2::text[]) RETURNING *",
            *params,
        )

    # --- Status transitions (all conditional) ---
    async def activate_scheduled_giveaway(self, giveaway_id: int) -> Optional[asyncpg.Record]:
        """Claims a scheduled giveaway whose start time has come. Only one caller can win."""
        return await self.pool.fetchrow(
            "UPDATE giveaways SET status = 'active' "
            "WHERE giveaway_id = $1 AND status = 'scheduled' RETURNING *",
            giveaway_id,
        )

    async def revert_giveaway_activation(self, giveaway_id: int) -> None:
        """Back to scheduled when posting the card failed in a way worth retrying."""
        await self.pool.execute(
            "UPDATE giveaways SET status = 'scheduled' WHERE giveaway_id = $1 AND status = 'active' AND message_id = 0",
            giveaway_id,
        )

    async def get_due_scheduled_giveaways(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT giveaway_id, guild_id FROM giveaways "
            "WHERE status = 'scheduled' AND starts_at IS NOT NULL AND starts_at <= NOW() ORDER BY starts_at ASC"
        )

    async def get_scheduled_giveaways(self, guild_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT * FROM giveaways WHERE guild_id = $1 AND status = 'scheduled' ORDER BY starts_at ASC",
            guild_id,
        )

    async def pause_giveaway(self, giveaway_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "UPDATE giveaways SET status = 'paused', paused_at = NOW() "
            "WHERE giveaway_id = $1 AND status = 'active' RETURNING *",
            giveaway_id,
        )

    async def resume_giveaway(self, giveaway_id: int) -> Optional[asyncpg.Record]:
        """Resumes a paused giveaway, pushing ends_at back by however long it was paused."""
        return await self.pool.fetchrow(
            """
            UPDATE giveaways
            SET status = 'active',
                ends_at = ends_at + GREATEST(NOW() - COALESCE(paused_at, NOW()), INTERVAL '0 seconds'),
                paused_at = NULL
            WHERE giveaway_id = $1 AND status = 'paused'
            RETURNING *
            """,
            giveaway_id,
        )

    async def mark_giveaway_concluding(self, giveaway_id: int) -> Optional[asyncpg.Record]:
        """Atomically claims an active or paused giveaway for drawing. Only one caller can win."""
        return await self.pool.fetchrow(
            "UPDATE giveaways SET status = 'concluding' "
            "WHERE giveaway_id = $1 AND status IN ('active', 'paused') RETURNING *",
            giveaway_id,
        )

    async def revert_giveaway_concluding(self, giveaway_id: int) -> None:
        """Puts a giveaway back to active if its draw failed half-way."""
        await self.pool.execute(
            "UPDATE giveaways SET status = 'active', paused_at = NULL WHERE giveaway_id = $1 AND status = 'concluding'",
            giveaway_id,
        )

    async def reset_stale_concluding_giveaways(self) -> int:
        """Startup sweep: nothing can be mid-draw in a fresh process, so any 'concluding'/'resolving' row is stuck."""
        res1 = await self.pool.execute("UPDATE giveaways SET status = 'active' WHERE status = 'concluding'")
        res2 = await self.pool.execute("UPDATE giveaways SET status = 'decision_pending' WHERE status = 'resolving'")
        total = 0
        for res in (res1, res2):
            try:
                total += int(str(res).split()[-1])
            except Exception:
                pass
        return total

    async def end_giveaway(
        self,
        giveaway_id: int,
        winners: List[int],
        expected: Iterable[str] = ("concluding", "resolving"),
    ) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "UPDATE giveaways SET status = 'ended', winners = $2::jsonb "
            "WHERE giveaway_id = $1 AND status = ANY($3::text[]) RETURNING *",
            giveaway_id,
            json.dumps([int(w) for w in winners]),
            list(expected),
        )

    async def cancel_giveaway(self, giveaway_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "UPDATE giveaways SET status = 'cancelled', winners = '[]'::jsonb "
            "WHERE giveaway_id = $1 AND status = ANY($2::text[]) RETURNING *",
            giveaway_id,
            list(CANCELLABLE_STATUSES),
        )

    async def set_giveaway_decision_pending(
        self,
        giveaway_id: int,
        finalists: List[int],
        decision_deadline: datetime,
    ) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            """
            UPDATE giveaways
            SET status = 'decision_pending',
                winners = $2::jsonb,
                decision_deadline = $3,
                split_steal_data = '{}'::jsonb
            WHERE giveaway_id = $1 AND status = 'concluding'
            RETURNING *
            """,
            giveaway_id,
            json.dumps([int(f) for f in finalists]),
            decision_deadline,
        )

    async def mark_giveaway_resolving(self, giveaway_id: int) -> Optional[asyncpg.Record]:
        """Claims a decision_pending giveaway for resolution (both chose, or the deadline passed)."""
        return await self.pool.fetchrow(
            "UPDATE giveaways SET status = 'resolving' "
            "WHERE giveaway_id = $1 AND status = 'decision_pending' RETURNING *",
            giveaway_id,
        )

    async def record_split_steal_decision(
        self, giveaway_id: int, user_id: int, decision: str
    ) -> Optional[Tuple[dict, List[int]]]:
        """
        Locks in a finalist's choice. Only works while the round is open, only for a current finalist,
        and only once per finalist. Returns (decisions, finalists) or None if refused.
        """
        row = await self.pool.fetchrow(
            """
            UPDATE giveaways
            SET split_steal_data = jsonb_set(COALESCE(split_steal_data, '{}'::jsonb), ARRAY[$2::text], to_jsonb($3::text), true)
            WHERE giveaway_id = $1
              AND status = 'decision_pending'
              AND winners @> to_jsonb(ARRAY[$4::bigint])
              AND NOT (COALESCE(split_steal_data, '{}'::jsonb) ? $2::text)
            RETURNING split_steal_data, winners
            """,
            giveaway_id,
            str(user_id),
            decision,
            int(user_id),
        )
        if not row:
            return None
        return _json_dict(row["split_steal_data"]), [int(w) for w in _json_list(row["winners"])]

    async def replace_giveaway_winners(
        self, giveaway_id: int, expected_winners: List[int], new_winners: List[int]
    ) -> Optional[asyncpg.Record]:
        """Reroll write. Fails (returns None) if someone else changed the winners in the meantime."""
        return await self.pool.fetchrow(
            """
            UPDATE giveaways SET winners = $3::jsonb
            WHERE giveaway_id = $1 AND status = 'ended' AND winners = $2::jsonb
            RETURNING *
            """,
            giveaway_id,
            json.dumps([int(w) for w in expected_winners]),
            json.dumps([int(w) for w in new_winners]),
        )

    async def delete_giveaway(self, giveaway_id: int) -> bool:
        """Deletes a giveaway and cascades its entries."""
        res = await self.pool.execute("DELETE FROM giveaways WHERE giveaway_id = $1", giveaway_id)
        return res != "DELETE 0"

    # --- Reads ---
    async def get_giveaway(self, giveaway_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow("SELECT * FROM giveaways WHERE giveaway_id = $1", giveaway_id)

    async def get_active_giveaways(
        self,
        guild_id: Optional[int] = None,
        include_paused: bool = False,
        include_decision_pending: bool = False,
    ) -> list[asyncpg.Record]:
        statuses = ["active"]
        if include_paused:
            statuses.append("paused")
        if include_decision_pending:
            statuses.append("decision_pending")
        if guild_id:
            return await self.pool.fetch(
                "SELECT * FROM giveaways WHERE guild_id = $1 AND status = ANY($2::text[]) ORDER BY ends_at ASC",
                guild_id,
                statuses,
            )
        return await self.pool.fetch(
            "SELECT * FROM giveaways WHERE status = ANY($1::text[]) ORDER BY ends_at ASC",
            statuses,
        )

    async def get_due_giveaway_ids(self) -> list[asyncpg.Record]:
        """Active giveaways whose timer ran out or whose participant cap is full."""
        return await self.pool.fetch(
            """
            SELECT g.giveaway_id, g.guild_id
            FROM giveaways g
            WHERE g.status = 'active'
              AND (
                g.ends_at <= NOW()
                OR (g.max_participants IS NOT NULL AND g.max_participants > 0
                    AND (SELECT COUNT(*) FROM giveaway_entries e WHERE e.giveaway_id = g.giveaway_id) >= g.max_participants)
              )
            ORDER BY g.ends_at ASC
            """
        )

    async def get_expired_decision_giveaways(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT giveaway_id, guild_id FROM giveaways "
            "WHERE status = 'decision_pending' AND decision_deadline IS NOT NULL AND decision_deadline <= NOW()"
        )

    async def get_guild_giveaways(self, guild_id: int, limit: int = 50) -> list[asyncpg.Record]:
        """All of a server's giveaways (live first, then most recent) with entrant counts."""
        return await self.pool.fetch(
            """
            SELECT g.*,
                   (SELECT COUNT(*) FROM giveaway_entries e WHERE e.giveaway_id = g.giveaway_id) AS entrant_count
            FROM giveaways g
            WHERE g.guild_id = $1
            ORDER BY
                CASE g.status
                    WHEN 'active' THEN 1
                    WHEN 'paused' THEN 2
                    WHEN 'decision_pending' THEN 3
                    WHEN 'scheduled' THEN 4
                    ELSE 5
                END,
                g.ends_at DESC
            LIMIT $2
            """,
            guild_id,
            limit,
        )

    # --- Entries ---
    async def try_add_giveaway_entry(self, giveaway_id: int, user_id: int, ticket_count: int = 1) -> str:
        """
        Adds an entry atomically. Locks the giveaway row so the cap can't be overshot and an entry can't
        slip in after the draw has started. Returns 'ok', 'exists', 'full' or 'closed'.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                gaw = await conn.fetchrow(
                    "SELECT status, ends_at, max_participants FROM giveaways WHERE giveaway_id = $1 FOR UPDATE",
                    giveaway_id,
                )
                if not gaw or gaw["status"] != "active":
                    return "closed"
                ends_at = gaw["ends_at"]
                now = await conn.fetchval("SELECT NOW()")
                if ends_at is not None and ends_at <= now:
                    return "closed"
                exists = await conn.fetchval(
                    "SELECT 1 FROM giveaway_entries WHERE giveaway_id = $1 AND user_id = $2",
                    giveaway_id,
                    user_id,
                )
                if exists:
                    return "exists"
                cap = gaw["max_participants"]
                if cap and cap > 0:
                    count = await conn.fetchval(
                        "SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id = $1", giveaway_id
                    )
                    if count >= cap:
                        return "full"
                await conn.execute(
                    "INSERT INTO giveaway_entries (giveaway_id, user_id, ticket_count) VALUES ($1, $2, $3)",
                    giveaway_id,
                    user_id,
                    ticket_count,
                )
                return "ok"

    async def update_giveaway_entry_tickets(self, giveaway_id: int, user_id: int, ticket_count: int) -> bool:
        """Re-enter: refresh an existing entry's tickets while the giveaway is still open."""
        res = await self.pool.execute(
            """
            UPDATE giveaway_entries e SET ticket_count = $3
            FROM giveaways g
            WHERE e.giveaway_id = $1 AND e.user_id = $2
              AND g.giveaway_id = e.giveaway_id AND g.status = 'active' AND g.ends_at > NOW()
            """,
            giveaway_id,
            user_id,
            ticket_count,
        )
        return res != "UPDATE 0"

    async def remove_giveaway_entry(self, giveaway_id: int, user_id: int) -> bool:
        """Withdraw an entry. Only allowed while the giveaway is active or paused."""
        res = await self.pool.execute(
            """
            DELETE FROM giveaway_entries e
            USING giveaways g
            WHERE e.giveaway_id = $1 AND e.user_id = $2
              AND g.giveaway_id = e.giveaway_id AND g.status = ANY($3::text[])
            """,
            giveaway_id,
            user_id,
            list(OPEN_STATUSES),
        )
        return res != "DELETE 0"

    async def get_giveaway_entries(self, giveaway_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT user_id, ticket_count, entered_at FROM giveaway_entries WHERE giveaway_id = $1 ORDER BY entered_at ASC",
            giveaway_id,
        )

    async def get_latest_giveaway_entrant(self, giveaway_id: int) -> Optional[int]:
        """Who entered last (the card's live line)."""
        return await self.pool.fetchval(
            "SELECT user_id FROM giveaway_entries WHERE giveaway_id = $1 ORDER BY entered_at DESC LIMIT 1",
            giveaway_id,
        )

    async def get_giveaway_entries_page(self, giveaway_id: int, offset: int, limit: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT user_id, ticket_count FROM giveaway_entries WHERE giveaway_id = $1 "
            "ORDER BY entered_at ASC LIMIT $2 OFFSET $3",
            giveaway_id,
            limit,
            offset,
        )

    async def get_user_giveaway_entry(self, giveaway_id: int, user_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "SELECT user_id, ticket_count, entered_at FROM giveaway_entries WHERE giveaway_id = $1 AND user_id = $2",
            giveaway_id,
            user_id,
        )

    async def get_giveaway_entry_count(self, giveaway_id: int) -> int:
        return int(await self.pool.fetchval(
            "SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id = $1", giveaway_id
        ) or 0)

    async def get_giveaway_pool_stats(self, giveaway_id: int) -> Tuple[int, int]:
        """(entrant_count, total_tickets) in one query."""
        row = await self.pool.fetchrow(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(ticket_count), 0) AS tickets FROM giveaway_entries WHERE giveaway_id = $1",
            giveaway_id,
        )
        return (int(row["cnt"]), int(row["tickets"])) if row else (0, 0)

    async def get_giveaway_entry_counts(self, giveaway_ids: List[int]) -> Dict[int, int]:
        if not giveaway_ids:
            return {}
        rows = await self.pool.fetch(
            "SELECT giveaway_id, COUNT(*) AS cnt FROM giveaway_entries WHERE giveaway_id = ANY($1::bigint[]) GROUP BY giveaway_id",
            list(giveaway_ids),
        )
        return {int(r["giveaway_id"]): int(r["cnt"]) for r in rows}

    async def get_giveaway_ticket_distribution(self, giveaway_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT ticket_count, COUNT(*) AS entrants FROM giveaway_entries WHERE giveaway_id = $1 "
            "GROUP BY ticket_count ORDER BY ticket_count",
            giveaway_id,
        )

    async def get_giveaway_top_entries(self, giveaway_id: int, limit: int = 5) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT user_id, ticket_count FROM giveaway_entries WHERE giveaway_id = $1 "
            "ORDER BY ticket_count DESC, entered_at ASC LIMIT $2",
            giveaway_id,
            limit,
        )

    # --- Audit ---
    async def record_giveaway_draw(
        self,
        giveaway_id: int,
        kind: str,
        triggered_by: Optional[int],
        pool_entrants: int,
        pool_tickets: int,
        winners: List[int],
        kept: Optional[List[int]] = None,
    ) -> None:
        try:
            await self.pool.execute(
                """
                INSERT INTO giveaway_draws (giveaway_id, kind, triggered_by, pool_entrants, pool_tickets, winners, kept)
                VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb)
                """,
                giveaway_id,
                kind,
                triggered_by,
                pool_entrants,
                pool_tickets,
                json.dumps([int(w) for w in winners]),
                json.dumps([int(k) for k in (kept or [])]),
            )
        except Exception as e:
            logger.error(f"Failed to record giveaway draw for #{giveaway_id}: {e}")
