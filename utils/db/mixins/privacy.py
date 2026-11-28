import logging
from typing import Any, Dict, Optional

logger = logging.getLogger("dexel.db")


class PrivacyMixin:
    """Per-user privacy switches, command counts and the notification inbox."""

    async def get_user_privacy_settings(self, user_id: int) -> Dict[str, bool]:
        """Fetch a user's privacy opt-outs (all False when the user has no row)."""
        row = await self.pool.fetchrow(
            """
            SELECT memory_storage_opt_out, activity_tracking_opt_out, telemetry_opt_out
            FROM user_settings
            WHERE user_id = $1
            """,
            user_id,
        )
        keys = ("memory_storage_opt_out", "activity_tracking_opt_out", "telemetry_opt_out")
        if not row:
            return {k: False for k in keys}
        return {k: bool(row[k]) for k in keys}

    async def set_user_privacy_settings(
        self,
        user_id: int,
        memory_storage_opt_out: Optional[bool] = None,
        activity_tracking_opt_out: Optional[bool] = None,
        telemetry_opt_out: Optional[bool] = None,
    ) -> None:
        """Upsert the given privacy opt-outs, leaving the others unchanged."""
        updates = {
            "memory_storage_opt_out": memory_storage_opt_out,
            "activity_tracking_opt_out": activity_tracking_opt_out,
            "telemetry_opt_out": telemetry_opt_out,
        }
        updates = {k: v for k, v in updates.items() if v is not None}
        if not updates:
            return
        cols = list(updates)
        placeholders = ", ".join(f"${i + 2}" for i in range(len(cols)))
        assignments = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols)
        await self.pool.execute(
            f"""
            INSERT INTO user_settings (user_id, {", ".join(cols)})
            VALUES ($1, {placeholders})
            ON CONFLICT (user_id) DO UPDATE SET {assignments}, updated_at = NOW()
            """,
            user_id,
            *updates.values(),
        )

    # --- Command counts and inbox --------------------------------------------------------------

    async def increment_command_stats(self, user_id: int) -> tuple:
        """Count one finished command for the user. Returns (user_total, global_total)."""
        user_total = await self.pool.fetchval(
            """
            INSERT INTO user_command_stats (user_id, total_commands, first_seen_at, last_command_at)
            VALUES ($1, 1, NOW(), NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET total_commands = user_command_stats.total_commands + 1, last_command_at = NOW()
            RETURNING total_commands
            """,
            user_id,
        )
        # The bot-wide total is a full-table SUM, so it is refreshed at most every 5 minutes and counted up locally.
        import time as _time

        cached = getattr(self, "_global_commands_cache", None)
        now = _time.monotonic()
        if cached is None or now - cached[1] > 300:
            total = await self.pool.fetchval("SELECT COALESCE(SUM(total_commands), 0) FROM user_command_stats")
            cached = [int(total or 0), now]
        else:
            cached[0] += 1
        self._global_commands_cache = cached
        return int(user_total or 0), cached[0]

    async def get_user_command_stats(self, user_id: int) -> int:
        """How many commands the user has run (0 when none)."""
        value = await self.pool.fetchval(
            "SELECT total_commands FROM user_command_stats WHERE user_id = $1", user_id
        )
        return int(value or 0)

    async def add_inbox_message(self, user_id: int, title: str, content: str,
                                dedupe_key: Optional[str] = None) -> None:
        """Add a notification to the user's inbox (a repeated dedupe_key is ignored)."""
        await self.pool.execute(
            """
            INSERT INTO user_inbox (user_id, title, content, dedupe_key)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING
            """,
            user_id,
            title[:256],
            content[:4000],
            dedupe_key,
        )

    # --- Export and erase ------------------------------------------------------------------------

    # (table, user column) a member's own data lives in. Server records (mod logs, tickets, giveaways they host,
    # invite ledgers, starboard posts) belong to the server and are kept.
    PERSONAL_TABLES = (
        ("user_settings", "user_id"),
        ("user_memory", "user_id"),
        ("user_about_me", "user_id"),
        ("user_ai_settings", "user_id"),
        ("user_ai_providers", "user_id"),
        ("user_token_usage", "user_id"),
        ("user_command_stats", "user_id"),
        ("user_inbox", "user_id"),
        ("reminders", "user_id"),
        ("afk_users", "user_id"),
        ("afk_mentions", "user_id"),
        ("user_activity_hourly", "user_id"),
        ("user_activity_daily", "user_id"),
        ("user_activity_monthly", "user_id"),
        ("giveaway_entries", "user_id"),
        ("music_liked_songs", "user_id"),
        ("music_saved_playlists", "user_id"),
        ("music_playlists", "owner_id"),
        ("member_invites", "user_id"),
        ("music_plays", "requested_by"),
    )
    # Never exported, even to their owner: stored secrets.
    EXPORT_HIDDEN_COLUMNS = {"encrypted_key"}

    async def export_user_data(self, user_id: int) -> Dict[str, Any]:
        """Everything stored about a user in PERSONAL_TABLES, one list of rows per table."""
        out: Dict[str, Any] = {"user_id": str(user_id)}
        for table, column in self.PERSONAL_TABLES:
            try:
                rows = await self.pool.fetch(f"SELECT * FROM {table} WHERE {column} = $1", user_id)
            except Exception as e:
                logger.warning(f"Export of {table} for {user_id} failed: {e}")
                out[table] = {"error": "could not be read"}
                continue
            out[table] = [
                {k: (str(v) if isinstance(v, int) and k.endswith("_id") else v)
                 for k, v in dict(r).items() if k not in self.EXPORT_HIDDEN_COLUMNS}
                for r in rows
            ]
        return out

    async def purge_user_data(self, user_id: int) -> Dict[str, int]:
        """Delete a user's rows from PERSONAL_TABLES in one transaction. Returns rows deleted per table."""
        deleted: Dict[str, int] = {}
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                for table, column in self.PERSONAL_TABLES:
                    res = await conn.execute(f"DELETE FROM {table} WHERE {column} = $1", user_id)
                    try:
                        deleted[table] = int(str(res).split()[-1])
                    except (ValueError, IndexError):
                        deleted[table] = 0
        try:
            from utils.ai_cache import ai_cache

            ai_cache.invalidate_user_memory(user_id)
            ai_cache.invalidate_user_settings(user_id)
            ai_cache.invalidate_user_usage(user_id)
        except Exception:
            pass
        logger.info("Erased user %s: %d rows", user_id, sum(deleted.values()))
        return deleted
