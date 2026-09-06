import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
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

    # --- AutoLog Configuration & Aggregated Stats (Supabase) ---
    async def get_autolog_config(self, guild_id: int) -> Dict[str, Any]:
        """Retrieve the AutoLog configuration for a guild with default fallbacks."""
        row = await self.pool.fetchrow(
            """
            SELECT channel_id, enabled,
                   log_bans, log_kicks, log_timeouts, log_unbans, log_slowmode,
                   log_member_joins, log_member_leaves, log_member_role_changes, log_member_nick_changes,
                   log_message_deletes, log_message_edits, log_bulk_deletes,
                   log_channel_updates, log_role_updates, log_server_updates, log_invite_events,
                   log_voice_events, log_automod
            FROM autolog_config
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {
                "guild_id": guild_id,
                "channel_id": None,
                "enabled": True,
                "log_bans": True,
                "log_kicks": True,
                "log_timeouts": True,
                "log_unbans": True,
                "log_slowmode": True,
                "log_member_joins": True,
                "log_member_leaves": True,
                "log_member_role_changes": True,
                "log_member_nick_changes": True,
                "log_message_deletes": True,
                "log_message_edits": True,
                "log_bulk_deletes": True,
                "log_channel_updates": True,
                "log_role_updates": True,
                "log_server_updates": True,
                "log_invite_events": True,
                "log_voice_events": True,
                "log_automod": True,
            }

        return {
            "guild_id": guild_id,
            "channel_id": row["channel_id"],
            "enabled": bool(row["enabled"]),
            "log_bans": bool(row["log_bans"]),
            "log_kicks": bool(row["log_kicks"]),
            "log_timeouts": bool(row["log_timeouts"]),
            "log_unbans": bool(row["log_unbans"]),
            "log_slowmode": bool(row["log_slowmode"]),
            "log_member_joins": bool(row["log_member_joins"]),
            "log_member_leaves": bool(row["log_member_leaves"]),
            "log_member_role_changes": bool(row["log_member_role_changes"]),
            "log_member_nick_changes": bool(row["log_member_nick_changes"]),
            "log_message_deletes": bool(row["log_message_deletes"]),
            "log_message_edits": bool(row["log_message_edits"]),
            "log_bulk_deletes": bool(row["log_bulk_deletes"]),
            "log_channel_updates": bool(row["log_channel_updates"]),
            "log_role_updates": bool(row["log_role_updates"]),
            "log_server_updates": bool(row["log_server_updates"]),
            "log_invite_events": bool(row["log_invite_events"]),
            "log_voice_events": bool(row["log_voice_events"]),
            "log_automod": bool(row["log_automod"]),
        }

    async def update_autolog_config(self, guild_id: int, **kwargs) -> None:
        """Update any subset of AutoLog configuration parameters atomically."""
        if not kwargs:
            return

        columns = []
        values = [guild_id]
        idx = 2

        for key, val in kwargs.items():
            columns.append(f"{key} = ${idx}")
            values.append(val)
            idx += 1

        cols_str = ", ".join(columns) + f", updated_at = NOW()"
        insert_cols = ", ".join(["guild_id"] + list(kwargs.keys()))
        insert_vals = ", ".join([f"${i}" for i in range(1, idx)])

        query = f"""
            INSERT INTO autolog_config ({insert_cols})
            VALUES ({insert_vals})
            ON CONFLICT (guild_id) DO UPDATE SET {cols_str}
        """
        await self.pool.execute(query, *values)

    async def set_autolog_channel(self, guild_id: int, channel_id: Optional[int]) -> None:
        """Set or disable the primary master AutoLog channel for a guild."""
        await self.update_autolog_config(guild_id, channel_id=channel_id)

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
            WHERE guild_id = $1 AND day >= CURRENT_DATE - ($2 * INTERVAL '1 day')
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
        try:
            # 1. autolog_config
            res = await self.pool.execute(
                "UPDATE autolog_config SET channel_id = $1 WHERE guild_id = $2 AND channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            if "UPDATE 1" in res:
                remapped["autolog"] = True

            # 2. greetings_config (join_channel_id, leave_channel_id)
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

            # 3. counting
            res = await self.pool.execute(
                "UPDATE counting SET channel_id = $1 WHERE guild_id = $2 AND channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            if "UPDATE 1" in res:
                remapped["counting"] = True

            # 4. starboard_config & starboard_messages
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

            # 5. guild_ai_settings
            res = await self.pool.execute(
                "UPDATE guild_ai_settings SET channel_id = $1 WHERE guild_id = $2 AND channel_id = $3",
                new_channel_id,
                guild_id,
                old_channel_id,
            )
            if "UPDATE 1" in res:
                remapped["ai"] = True

        except Exception as e:
            logger.error(f"[DB] Failed to remap channel {old_channel_id} -> {new_channel_id} in guild {guild_id}: {e}", exc_info=True)
        return remapped

    # --- Dehoist Configuration (Supabase) ---
    async def get_dehoist_config(self, guild_id: int) -> Dict[str, Any]:
        """Retrieve the Dehoist configuration for a guild with default fallbacks."""
        row = await self.pool.fetchrow(
            """
            SELECT auto_dehoist_enabled, action_mode, fallback_name,
                   custom_hoist_chars, exempt_roles, ignore_bots, log_actions
            FROM dehoist_config
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {
                "guild_id": guild_id,
                "auto_dehoist_enabled": False,
                "action_mode": "strip",
                "fallback_name": "Dehoisted {username}",
                "custom_hoist_chars": "",
                "exempt_roles": [],
                "ignore_bots": True,
                "log_actions": True,
            }

        exempt_roles = row["exempt_roles"]
        if isinstance(exempt_roles, str):
            try:
                exempt_roles = json.loads(exempt_roles)
            except Exception:
                exempt_roles = []
        elif not isinstance(exempt_roles, list):
            exempt_roles = []

        return {
            "guild_id": guild_id,
            "auto_dehoist_enabled": bool(row["auto_dehoist_enabled"]),
            "action_mode": str(row["action_mode"] or "strip"),
            "fallback_name": str(row["fallback_name"] or "Dehoisted {username}"),
            "custom_hoist_chars": str(row["custom_hoist_chars"] or ""),
            "exempt_roles": exempt_roles,
            "ignore_bots": bool(row["ignore_bots"]),
            "log_actions": bool(row["log_actions"]),
        }

    async def update_dehoist_config(self, guild_id: int, **kwargs) -> None:
        """Update any subset of Dehoist configuration parameters atomically."""
        if not kwargs:
            return

        columns = []
        values = [guild_id]
        idx = 2

        for key, val in kwargs.items():
            if key == "exempt_roles" and isinstance(val, (list, tuple, set)):
                val = json.dumps(list(val))
            columns.append(f"{key} = ${idx}")
            values.append(val)
            idx += 1

        cols_str = ", ".join(columns) + f", updated_at = NOW()"
        insert_cols = ", ".join(["guild_id"] + list(kwargs.keys()))
        insert_vals = ", ".join([f"${i}" for i in range(1, idx)])

        query = f"""
            INSERT INTO dehoist_config ({insert_cols})
            VALUES ({insert_vals})
            ON CONFLICT (guild_id) DO UPDATE SET {cols_str}
        """
        await self.pool.execute(query, *values)

