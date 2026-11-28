import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class TicketsMixin:
    pool: Any

    # --- Ticketing System (Supabase) ---
    # Ticket settings are read and written with get_module_config / update_module_config (utils/modules/specs/tickets.py).

    # Channels of open tickets, so on_message can skip every other channel without a query. Loaded once; every
    # open / close / delete below keeps it in step (all ticket writes go through this mixin, in this process).
    _open_ticket_channels: Optional[set] = None

    async def is_open_ticket_channel(self, channel_id: int) -> bool:
        if self._open_ticket_channels is None:
            rows = await self.pool.fetch("SELECT channel_id FROM tickets WHERE status = 'open'")
            self._open_ticket_channels = {int(r["channel_id"]) for r in rows}
        return channel_id in self._open_ticket_channels

    def _mark_ticket_channel(self, channel_id: int, is_open: bool) -> None:
        if self._open_ticket_channels is not None:
            (self._open_ticket_channels.add if is_open else self._open_ticket_channels.discard)(channel_id)

    async def create_ticket(self, guild_id: int, channel_id: int, user_id: int, ai_active: bool,
                            number: Optional[int] = None, topic: Optional[str] = None,
                            reason: Optional[str] = None) -> asyncpg.Record:
        self._mark_ticket_channel(channel_id, True)
        return await self.pool.fetchrow(
            """
            INSERT INTO tickets (guild_id, channel_id, user_id, status, ai_active, last_message_by, created_at,
                                 last_message_at, number, topic, reason)
            VALUES ($1, $2, $3, 'open', $4, 'user', NOW(), NOW(), $5, $6, $7)
            RETURNING *
            """,
            guild_id,
            channel_id,
            user_id,
            ai_active,
            number,
            topic,
            reason,
        )

    async def next_ticket_number(self, guild_id: int) -> int:
        """The server's next ticket number (1, 2, 3, ...). Atomic, never reused, no upper limit."""
        val = await self.pool.fetchval(
            """
            INSERT INTO ticket_configs (guild_id, ticket_counter) VALUES ($1, 1)
            ON CONFLICT (guild_id) DO UPDATE SET ticket_counter = ticket_configs.ticket_counter + 1
            RETURNING ticket_counter
            """,
            guild_id,
        )
        return int(val or 1)

    async def set_ticket_card(self, channel_id: int, message_id: int) -> None:
        await self.pool.execute("UPDATE tickets SET card_message_id = $2 WHERE channel_id = $1", channel_id, message_id)

    async def claim_ticket_db(self, channel_id: int, staff_id: int) -> bool:
        """Staff take an open, unclaimed ticket (AI pauses). False if it is closed or someone has it."""
        res = await self.pool.execute(
            """
            UPDATE tickets SET claimed_by = $2, claimed_at = NOW(), ai_active = FALSE
            WHERE channel_id = $1 AND status = 'open' AND claimed_by IS NULL
            """,
            channel_id,
            staff_id,
        )
        return "UPDATE 1" in res

    async def release_ticket_db(self, channel_id: int) -> bool:
        res = await self.pool.execute(
            "UPDATE tickets SET claimed_by = NULL, claimed_at = NULL WHERE channel_id = $1 AND status = 'open' "
            "AND claimed_by IS NOT NULL",
            channel_id,
        )
        return "UPDATE 1" in res

    async def mark_ticket_staff_called(self, channel_id: int) -> None:
        await self.pool.execute(
            "UPDATE tickets SET staff_called_at = NOW(), ai_active = FALSE WHERE channel_id = $1 AND status = 'open'",
            channel_id,
        )

    async def list_tickets(self, guild_id: int, status: str = "open", limit: int = 50,
                           offset: int = 0) -> list[asyncpg.Record]:
        """Tickets for the website list, newest first (open ones oldest first: who has waited longest)."""
        order = "created_at ASC" if status == "open" else "COALESCE(closed_at, created_at) DESC"
        return await self.pool.fetch(
            f"""
            SELECT id, channel_id, user_id, status, number, topic, reason, claimed_by, claimed_at, staff_called_at,
                   ai_active, last_message_by, created_at, closed_at, closed_by_id
            FROM tickets WHERE guild_id = $1 AND status = $2
            ORDER BY {order} LIMIT $3 OFFSET $4
            """,
            guild_id,
            status,
            limit,
            offset,
        )

    async def ticket_queue_stats(self, guild_id: int) -> Dict[str, Any]:
        """Counts for the panel's live line and the website board."""
        row = await self.pool.fetchrow(
            """
            SELECT
              COUNT(*) FILTER (WHERE status = 'open') AS open,
              COUNT(*) FILTER (WHERE status = 'open' AND claimed_by IS NULL AND last_message_by <> 'staff') AS waiting,
              COUNT(*) FILTER (WHERE status = 'open' AND (claimed_by IS NOT NULL OR last_message_by = 'staff')) AS serving,
              COUNT(*) FILTER (WHERE created_at >= date_trunc('day', NOW())) AS today,
              MIN(created_at) FILTER (WHERE status = 'open' AND claimed_by IS NULL AND last_message_by <> 'staff') AS oldest_wait
            FROM tickets WHERE guild_id = $1
            """,
            guild_id,
        )
        out = dict(row) if row else {}
        return {
            "open": int(out.get("open") or 0),
            "waiting": int(out.get("waiting") or 0),
            "serving": int(out.get("serving") or 0),
            "today": int(out.get("today") or 0),
            "oldest_wait": out.get("oldest_wait"),
        }

    async def get_ticket_by_channel(self, channel_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow("SELECT * FROM tickets WHERE channel_id = $1", channel_id)

    async def get_user_open_ticket(self, guild_id: int, user_id: int) -> Optional[asyncpg.Record]:
        """Check if user already has an active open ticket in the guild."""
        return await self.pool.fetchrow(
            """
            SELECT channel_id, number, created_at FROM tickets
            WHERE guild_id = $1 AND user_id = $2 AND status = 'open'
            LIMIT 1
            """,
            guild_id,
            user_id,
        )

    async def count_user_open_tickets(self, guild_id: int, user_id: int) -> int:
        """Count active open tickets belonging to user in the guild."""
        val = await self.pool.fetchval(
            """
            SELECT COUNT(*) FROM tickets
            WHERE guild_id = $1 AND user_id = $2 AND status = 'open'
            """,
            guild_id,
            user_id,
        )
        return int(val or 0)

    async def touch_ticket_activity(self, channel_id: int, last_message_by: str = "user") -> None:
        """Updates last_message_at and last_message_by for an active ticket."""
        await self.pool.execute(
            """
            UPDATE tickets
            SET last_message_at = NOW(), last_message_by = $2
            WHERE channel_id = $1 AND status = 'open'
            """,
            channel_id,
            last_message_by,
        )

    async def update_ticket_ai_state(
        self,
        channel_id: int,
        ai_active: bool,
        last_message_by: str = "user",
        update_ai_time: bool = False,
    ) -> None:
        if update_ai_time:
            await self.pool.execute(
                """
                UPDATE tickets
                SET ai_active = $2, last_message_by = $3, last_ai_message_at = NOW(), last_message_at = NOW()
                WHERE channel_id = $1
                """,
                channel_id,
                ai_active,
                last_message_by,
            )
        else:
            await self.pool.execute(
                """
                UPDATE tickets
                SET ai_active = $2, last_message_by = $3, last_message_at = NOW()
                WHERE channel_id = $1
                """,
                channel_id,
                ai_active,
                last_message_by,
            )

    async def close_ticket_db(self, channel_id: int, closed_by_id: int) -> bool:
        """Atomically closes an open ticket. Returns True if closed, False if already closed or not found."""
        res = await self.pool.execute(
            """
            UPDATE tickets
            SET status = 'closed', closed_at = NOW(), closed_by_id = $2, ai_active = FALSE
            WHERE channel_id = $1 AND status = 'open'
            """,
            channel_id,
            closed_by_id,
        )
        self._mark_ticket_channel(channel_id, False)
        return "UPDATE 1" in res

    async def delete_ticket_db(self, channel_id: int) -> None:
        await self.pool.execute("DELETE FROM tickets WHERE channel_id = $1", channel_id)
        self._mark_ticket_channel(channel_id, False)

    async def get_inactive_tickets(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """
            SELECT t.channel_id, t.guild_id, t.user_id, tc.auto_close_seconds,
                   EXTRACT(EPOCH FROM (NOW() - COALESCE(t.last_message_at, t.last_ai_message_at, t.created_at))) as elapsed_seconds
            FROM tickets t
            JOIN ticket_configs tc ON t.guild_id = tc.guild_id
            WHERE t.status = 'open'
              AND tc.auto_close_seconds IS NOT NULL
              AND tc.auto_close_seconds > 0
              AND NOW() - COALESCE(t.last_message_at, t.last_ai_message_at, t.created_at) >= (0.7 * tc.auto_close_seconds || ' seconds')::INTERVAL
            """
        )

    # Maintain backward compatibility
    get_inactive_ai_tickets = get_inactive_tickets

    # --- Ticket FAQ Knowledge Base (RAG) ---
    async def get_ticket_faqs(self, guild_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT id, guild_id, question, answer, embedding, embedding_model, created_at FROM ticket_faqs WHERE guild_id = $1 ORDER BY id ASC",
            guild_id,
        )

    async def add_ticket_faq(
        self,
        guild_id: int,
        question: str,
        answer: str,
        embedding: Optional[List[float]] = None,
        created_by: Optional[int] = None,
        embedding_model: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Adds an FAQ up to a maximum of 25 per guild."""
        count_row = await self.pool.fetchrow(
            "SELECT COUNT(*) as cnt FROM ticket_faqs WHERE guild_id = $1",
            guild_id,
        )
        if count_row and count_row["cnt"] >= 25:
            return False, "This server has 25 FAQs, the most it can have. Remove one first."

        emb_json = json.dumps(embedding) if embedding else None
        await self.pool.execute(
            """
            INSERT INTO ticket_faqs (guild_id, question, answer, embedding, embedding_model)
            VALUES ($1, $2, $3, $4, $5)
            """,
            guild_id,
            question.strip(),
            answer.strip(),
            emb_json,
            embedding_model if embedding else None,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_server_context(guild_id)
        except Exception:
            pass
        return True, "FAQ added."

    async def delete_ticket_faq(self, guild_id: int, faq_id: int) -> bool:
        res = await self.pool.execute(
            "DELETE FROM ticket_faqs WHERE guild_id = $1 AND id = $2",
            guild_id,
            faq_id,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_server_context(guild_id)
        except Exception:
            pass
        return "DELETE 1" in res

