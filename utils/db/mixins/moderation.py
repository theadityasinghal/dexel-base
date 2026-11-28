import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
import re
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class ModerationMixin:
    pool: Any

    # --- Moderation Logs & Tempbans (Supabase) ---
    async def add_mod_log(
        self,
        guild_id: int,
        target_id: int,
        moderator_id: int,
        action_type: str,
        reason: Optional[str] = None,
        duration_seconds: Optional[int] = None,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO mod_logs (guild_id, target_id, moderator_id, action_type, reason, duration_seconds)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            guild_id,
            target_id,
            moderator_id,
            action_type,
            reason,
            duration_seconds,
        )

    async def get_mod_logs(
        self,
        guild_id: int,
        target_id: Optional[int] = None,
        limit: int = 15,
    ) -> list[asyncpg.Record]:
        if target_id is not None:
            return await self.pool.fetch(
                """
                SELECT id, target_id, moderator_id, action_type, reason, duration_seconds, created_at
                FROM mod_logs
                WHERE guild_id = $1 AND target_id = $2
                ORDER BY created_at DESC
                LIMIT $3
                """,
                guild_id,
                target_id,
                limit,
            )
        else:
            return await self.pool.fetch(
                """
                SELECT id, target_id, moderator_id, action_type, reason, duration_seconds, created_at
                FROM mod_logs
                WHERE guild_id = $1
                ORDER BY created_at DESC
                LIMIT $2
                """,
                guild_id,
                limit,
            )

    async def add_temp_ban(self, guild_id: int, user_id: int, unban_at: Any) -> None:
        await self.pool.execute(
            """
            INSERT INTO temp_bans (guild_id, user_id, unban_at)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, user_id) DO UPDATE SET unban_at = EXCLUDED.unban_at
            """,
            guild_id,
            user_id,
            unban_at,
        )

    async def remove_temp_ban(self, guild_id: int, user_id: int) -> None:
        await self.pool.execute(
            "DELETE FROM temp_bans WHERE guild_id = $1 AND user_id = $2",
            guild_id,
            user_id,
        )

    async def get_expired_temp_bans(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT guild_id, user_id FROM temp_bans WHERE unban_at <= NOW()"
        )

    # --- AutoLog aggregated stats (settings: get_module_config("autolog", ...)) ---
    async def increment_autolog_count(self, guild_id: int, event_category: str, event_type: str) -> None:
        """Increment the daily event counter for an autolog event."""
        try:
            await self.pool.execute(
                """
                INSERT INTO autolog_events_daily (guild_id, event_category, event_type, day, count)
                VALUES ($1, $2, $3, CURRENT_DATE, 1)
                ON CONFLICT (guild_id, event_type, day)
                DO UPDATE SET count = autolog_events_daily.count + 1
                """,
                guild_id,
                event_category,
                event_type,
            )
        except Exception:
            pass

    async def get_autolog_stats_summary(self, guild_id: int, days: int = 7) -> Dict[str, Any]:
        """Aggregate event counts by category and type over the past N days and today."""
        today_rows = await self.pool.fetch(
            """
            SELECT event_category, event_type, SUM(count) as total
            FROM autolog_events_daily
            WHERE guild_id = $1 AND day = CURRENT_DATE
            GROUP BY event_category, event_type
            ORDER BY total DESC
            """,
            guild_id,
        )

        weekly_rows = await self.pool.fetch(
            """
            SELECT event_category, event_type, SUM(count) as total
            FROM autolog_events_daily
            WHERE guild_id = $1 AND day > CURRENT_DATE - ($2 * INTERVAL '1 day')  -- exactly `days` days, today included
            GROUP BY event_category, event_type
            ORDER BY total DESC
            """,
            guild_id,
            days,
        )

        today_counts = {r["event_type"]: int(r["total"]) for r in today_rows}
        today_category = {}
        for r in today_rows:
            cat = r["event_category"]
            today_category[cat] = today_category.get(cat, 0) + int(r["total"])

        weekly_counts = {r["event_type"]: int(r["total"]) for r in weekly_rows}
        weekly_category = {}
        for r in weekly_rows:
            cat = r["event_category"]
            weekly_category[cat] = weekly_category.get(cat, 0) + int(r["total"])

        return {
            "today_total": sum(today_counts.values()),
            "weekly_total": sum(weekly_counts.values()),
            "today_by_category": today_category,
            "weekly_by_category": weekly_category,
            "today_by_type": today_counts,
            "weekly_by_type": weekly_counts,
        }

    async def remap_channel_id(self, guild_id: int, old_channel_id: int, new_channel_id: int) -> Dict[str, bool]:
        """Remaps an old channel ID to a new channel ID across server feature configs (e.g. after a nuke)."""
        remapped: Dict[str, bool] = {}

        # 1. autolog_config
        try:
            res = await self.pool.execute(
                "UPDATE autolog_config SET channel_id = $1 WHERE guild_id = $2 AND channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            if "UPDATE 1" in res:
                remapped["autolog"] = True
        except Exception as e:
            logger.warning(f"[DB Remap] autolog failed for guild {guild_id}: {e}")

        # 2. greetings_config (join_channel_id, leave_channel_id)
        try:
            res = await self.pool.execute(
                """
                UPDATE greetings_config
                SET join_channel_id = CASE WHEN join_channel_id = $1 THEN $2 ELSE join_channel_id END,
                    leave_channel_id = CASE WHEN leave_channel_id = $1 THEN $2 ELSE leave_channel_id END
                WHERE guild_id = $3 AND (join_channel_id = $1 OR leave_channel_id = $1)
                """,
                old_channel_id,
                new_channel_id,
                guild_id,
            )
            if "UPDATE" in res and not res.endswith(" 0"):
                remapped["greetings"] = True
        except Exception as e:
            logger.warning(f"[DB Remap] greetings failed for guild {guild_id}: {e}")

        # 3. counting
        try:
            res = await self.pool.execute(
                "UPDATE counting SET channel_id = $1 WHERE guild_id = $2 AND channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            if "UPDATE 1" in res:
                remapped["counting"] = True
        except Exception as e:
            logger.warning(f"[DB Remap] counting failed for guild {guild_id}: {e}")

        # 4. starboard_config & starboard_messages
        try:
            res = await self.pool.execute(
                "UPDATE starboard_config SET channel_id = $1 WHERE guild_id = $2 AND channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            if "UPDATE 1" in res:
                remapped["starboard"] = True

            # Update ignore_channels if old_channel_id is in the list
            cfg_row = await self.pool.fetchrow("SELECT ignore_channels FROM starboard_config WHERE guild_id = $1", guild_id)
            if cfg_row and cfg_row["ignore_channels"]:
                try:
                    raw_ic = cfg_row["ignore_channels"]
                    ic_list = json.loads(raw_ic) if isinstance(raw_ic, str) else list(raw_ic)
                    if old_channel_id in ic_list:
                        new_ic = [new_channel_id if c == old_channel_id else c for c in ic_list]
                        await self.pool.execute(
                            "UPDATE starboard_config SET ignore_channels = $1::jsonb WHERE guild_id = $2",
                            json.dumps(new_ic),
                            guild_id,
                        )
                except Exception:
                    pass

            await self.pool.execute(
                "UPDATE starboard_messages SET channel_id = $1 WHERE guild_id = $2 AND channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            await self.pool.execute(
                "UPDATE starboard_messages SET starboard_channel_id = $1 WHERE guild_id = $2 AND starboard_channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
        except Exception as e:
            logger.warning(f"[DB Remap] starboard failed for guild {guild_id}: {e}")

        # 5. ai_config
        try:
            res = await self.pool.execute(
                "UPDATE ai_config SET channel_id = $1 WHERE guild_id = $2 AND channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            if "UPDATE 1" in res:
                remapped["ai"] = True
        except Exception as e:
            logger.warning(f"[DB Remap] ai_config failed for guild {guild_id}: {e}")

        # 6. music_config (dedicated_channel_id)
        try:
            res = await self.pool.execute(
                "UPDATE music_config SET dedicated_channel_id = $1 WHERE guild_id = $2 AND dedicated_channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            if "UPDATE 1" in res:
                remapped["music"] = True
        except Exception as e:
            logger.warning(f"[DB Remap] music_config failed for guild {guild_id}: {e}")

        # 7. guild_activity_settings (dedicated_channel_id)
        try:
            res = await self.pool.execute(
                "UPDATE guild_activity_settings SET dedicated_channel_id = $1 WHERE guild_id = $2 AND dedicated_channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            if "UPDATE 1" in res:
                remapped["activity"] = True
        except Exception as e:
            logger.warning(f"[DB Remap] guild_activity_settings failed for guild {guild_id}: {e}")

        # 8. ticket_configs (panel_channel_id, log_channel_id)
        try:
            res = await self.pool.execute(
                """
                UPDATE ticket_configs
                SET panel_channel_id = CASE WHEN panel_channel_id = $1 THEN $2 ELSE panel_channel_id END,
                    log_channel_id = CASE WHEN log_channel_id = $1 THEN $2 ELSE log_channel_id END
                WHERE guild_id = $3 AND (panel_channel_id = $1 OR log_channel_id = $1)
                """,
                old_channel_id,
                new_channel_id,
                guild_id,
            )
            if "UPDATE" in res and not res.endswith(" 0"):
                remapped["tickets"] = True
        except Exception as e:
            logger.warning(f"[DB Remap] ticket_configs failed for guild {guild_id}: {e}")

        # 9. feed_subscriptions (channel_id)
        try:
            res = await self.pool.execute(
                "UPDATE feed_subscriptions SET channel_id = $1 WHERE guild_id = $2 AND channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            if "UPDATE" in res and not res.endswith(" 0"):
                remapped["feeds"] = True
        except Exception as e:
            logger.warning(f"[DB Remap] feed_subscriptions failed for guild {guild_id}: {e}")

        # 10. sticky_messages (channel_id)
        try:
            res = await self.pool.execute(
                "UPDATE sticky_messages SET channel_id = $1, last_message_id = NULL WHERE guild_id = $2 AND channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            if "UPDATE 1" in res:
                remapped["sticky"] = True
        except Exception as e:
            logger.warning(f"[DB Remap] sticky_messages failed for guild {guild_id}: {e}")

        return remapped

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
