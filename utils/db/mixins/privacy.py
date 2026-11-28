import logging
from typing import Dict, Optional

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
        global_total = await self.pool.fetchval("SELECT COALESCE(SUM(total_commands), 0) FROM user_command_stats")
        return int(user_total or 0), int(global_total or 0)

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
