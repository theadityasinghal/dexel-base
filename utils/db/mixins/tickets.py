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
    async def get_ticket_config(self, guild_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "SELECT * FROM ticket_configs WHERE guild_id = $1",
            guild_id,
        )

    async def set_ticket_config(
        self,
        guild_id: int,
        category_id: int,
        staff_role_id: int,
        embed_title: str,
        embed_description: str,
        log_channel_id: int,
        ai_enabled: bool = True,
        ai_system_prompt: str = "",
        auto_close_seconds: int = 300,
        embed_color: int = 3447003,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO ticket_configs (
                guild_id, category_id, staff_role_id, embed_title, embed_description,
                log_channel_id, ai_enabled, ai_system_prompt, auto_close_seconds, embed_color
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            ON CONFLICT (guild_id) DO UPDATE SET
                category_id = EXCLUDED.category_id,
                staff_role_id = EXCLUDED.staff_role_id,
                embed_title = EXCLUDED.embed_title,
                embed_description = EXCLUDED.embed_description,
                log_channel_id = EXCLUDED.log_channel_id,
                ai_enabled = EXCLUDED.ai_enabled,
                ai_system_prompt = EXCLUDED.ai_system_prompt,
                auto_close_seconds = EXCLUDED.auto_close_seconds,
                embed_color = EXCLUDED.embed_color
            """,
            guild_id,
            category_id,
            staff_role_id,
            embed_title,
            embed_description,
            log_channel_id,
            ai_enabled,
            ai_system_prompt,
            auto_close_seconds,
            embed_color,
        )

    async def update_ticket_panel(self, guild_id: int, panel_channel_id: int, panel_message_id: int) -> None:
        await self.pool.execute(
            """
            UPDATE ticket_configs
            SET panel_channel_id = $2, panel_message_id = $3
            WHERE guild_id = $1
            """,
            guild_id,
            panel_channel_id,
            panel_message_id,
        )

    async def delete_ticket_config(self, guild_id: int) -> None:
        await self.pool.execute("DELETE FROM ticket_configs WHERE guild_id = $1", guild_id)

    async def create_ticket(self, guild_id: int, channel_id: int, user_id: int, ai_active: bool) -> asyncpg.Record:
        return await self.pool.fetchrow(
            """
            INSERT INTO tickets (guild_id, channel_id, user_id, status, ai_active, last_message_by, created_at)
            VALUES ($1, $2, $3, 'open', $4, 'user', NOW())
            RETURNING *
            """,
            guild_id,
            channel_id,
            user_id,
            ai_active,
        )

    async def get_ticket_by_channel(self, channel_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow("SELECT * FROM tickets WHERE channel_id = $1", channel_id)

    async def update_ticket_ai_state(
        self,
        channel_id: int,
        ai_active: bool,
        last_message_by: str,
        update_ai_time: bool = False,
    ) -> None:
        if update_ai_time:
            await self.pool.execute(
                """
                UPDATE tickets
                SET ai_active = $2, last_message_by = $3, last_ai_message_at = NOW()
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
                SET ai_active = $2, last_message_by = $3
                WHERE channel_id = $1
                """,
                channel_id,
                ai_active,
                last_message_by,
            )

    async def close_ticket_db(self, channel_id: int, closed_by_id: int) -> None:
        await self.pool.execute(
            """
            UPDATE tickets
            SET status = 'closed', closed_at = NOW(), closed_by_id = $2, ai_active = FALSE
            WHERE channel_id = $1
            """,
            channel_id,
            closed_by_id,
        )

    async def delete_ticket_db(self, channel_id: int) -> None:
        await self.pool.execute("DELETE FROM tickets WHERE channel_id = $1", channel_id)

    async def get_inactive_ai_tickets(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """
            SELECT t.channel_id, t.guild_id, t.user_id, tc.auto_close_seconds,
                   EXTRACT(EPOCH FROM (NOW() - t.last_ai_message_at)) as elapsed_seconds
            FROM tickets t
            JOIN ticket_configs tc ON t.guild_id = tc.guild_id
            WHERE t.status = 'open'
              AND t.ai_active = TRUE
              AND t.last_message_by = 'ai'
              AND t.last_ai_message_at IS NOT NULL
              AND NOW() - t.last_ai_message_at >= (0.7 * tc.auto_close_seconds || ' seconds')::INTERVAL
            """
        )

    # --- Ticket FAQ Knowledge Base (RAG) ---
    async def get_ticket_faqs(self, guild_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT id, guild_id, question, answer, embedding, created_at FROM ticket_faqs WHERE guild_id = $1 ORDER BY id ASC",
            guild_id,
        )

    async def add_ticket_faq(
        self,
        guild_id: int,
        question: str,
        answer: str,
        embedding: Optional[List[float]] = None,
        created_by: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """Adds an FAQ up to a maximum of 10 per guild."""
        count_row = await self.pool.fetchrow(
            "SELECT COUNT(*) as cnt FROM ticket_faqs WHERE guild_id = $1",
            guild_id,
        )
        if count_row and count_row["cnt"] >= 10:
            return False, "Maximum limit of 10 FAQs reached for this server."

        emb_json = json.dumps(embedding) if embedding else None
        await self.pool.execute(
            """
            INSERT INTO ticket_faqs (guild_id, question, answer, embedding)
            VALUES ($1, $2, $3, $4)
            """,
            guild_id,
            question.strip(),
            answer.strip(),
            emb_json,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_server_context(guild_id)
        except Exception:
            pass
        return True, "FAQ successfully added."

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

