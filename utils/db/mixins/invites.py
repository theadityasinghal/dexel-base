import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class InvitesMixin:
    pool: Any

    # --- Invite Tracking System (Supabase / Postgres) ---
    # Invite settings are read and written with get_module_config / update_module_config (utils/modules/specs/invites.py).

    async def get_invite_roles(self, guild_id: int) -> List[asyncpg.Record]:
        """Fetch all invite role milestone tiers for a guild ordered by threshold ascending."""
        return await self.pool.fetch(
            """
            SELECT role_id, threshold
            FROM invite_roles
            WHERE guild_id = $1
            ORDER BY threshold ASC
            """,
            guild_id,
        )

    async def add_invite_role(self, guild_id: int, role_id: int, threshold: int) -> None:
        """Add or update an invite role milestone tier."""
        await self.pool.execute(
            """
            INSERT INTO invite_roles (guild_id, role_id, threshold)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, role_id) DO UPDATE SET threshold = $3, created_at = NOW()
            """,
            guild_id,
            role_id,
            threshold,
        )

    async def remove_invite_role(self, guild_id: int, role_id: int) -> bool:
        """Remove an invite role milestone tier."""
        res = await self.pool.execute(
            "DELETE FROM invite_roles WHERE guild_id = $1 AND role_id = $2",
            guild_id,
            role_id,
        )
        return "DELETE 1" in res

    async def get_user_invites(self, guild_id: int, user_id: int) -> Dict[str, int]:
        """Fetch regular, leaves, fakes, and calculated net invites for a user."""
        row = await self.pool.fetchrow(
            """
            SELECT regular, leaves, fakes
            FROM member_invites
            WHERE guild_id = $1 AND user_id = $2
            """,
            guild_id,
            user_id,
        )
        if not row:
            return {"regular": 0, "leaves": 0, "fakes": 0, "net": 0}
        reg = int(row["regular"] or 0)
        leaves = int(row["leaves"] or 0)
        fakes = int(row["fakes"] or 0)
        net = reg - leaves - fakes
        return {"regular": reg, "leaves": leaves, "fakes": fakes, "net": net}

    async def get_user_invite_rank(
        self,
        guild_id: int,
        user_id: int,
        since_dt: Optional[datetime] = None,
    ) -> Tuple[int, int]:
        """Return (user_rank, total_recruiters) in the guild based on Net Invites."""
        if since_dt:
            row = await self.pool.fetchrow(
                """
                WITH ranked AS (
                    SELECT
                        inviter_id as user_id,
                        (COUNT(*) - COUNT(*) FILTER (WHERE is_left = TRUE AND is_fake = FALSE) - COUNT(*) FILTER (WHERE is_fake = TRUE)) as net,
                        COUNT(*) as regular,
                        ROW_NUMBER() OVER (
                            ORDER BY (COUNT(*) - COUNT(*) FILTER (WHERE is_left = TRUE AND is_fake = FALSE) - COUNT(*) FILTER (WHERE is_fake = TRUE)) DESC,
                                     COUNT(*) DESC,
                                     inviter_id ASC
                        ) as rank
                    FROM invite_joins_ledger
                    WHERE guild_id = $1 AND inviter_id IS NOT NULL AND inviter_id <> joined_user_id AND source_type = 'invite' AND joined_at >= $2
                    GROUP BY inviter_id
                )
                SELECT
                    COALESCE((SELECT rank FROM ranked WHERE user_id = $3), 0) as user_rank,
                    (SELECT COUNT(*) FROM ranked) as total_recruiters
                """,
                guild_id,
                since_dt,
                user_id,
            )
        else:
            row = await self.pool.fetchrow(
                """
                WITH ranked AS (
                    SELECT
                        user_id,
                        ROW_NUMBER() OVER (ORDER BY (regular - leaves - fakes) DESC, regular DESC, user_id ASC) as rank
                    FROM member_invites
                    WHERE guild_id = $1 AND regular > 0
                )
                SELECT
                    COALESCE((SELECT rank FROM ranked WHERE user_id = $2), 0) as user_rank,
                    (SELECT COUNT(*) FROM ranked) as total_recruiters
                """,
                guild_id,
                user_id,
            )
        if not row:
            return 0, 0
        return int(row["user_rank"] or 0), int(row["total_recruiters"] or 0)

    async def get_invite_leaderboard(
        self,
        guild_id: int,
        limit: int = 10,
        offset: int = 0,
        since_dt: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch paginated top recruiters in a guild ordered by Net Invites with optional time filter."""
        if since_dt:
            rows = await self.pool.fetch(
                """
                SELECT
                    inviter_id as user_id,
                    COUNT(*) as regular,
                    COUNT(*) FILTER (WHERE is_left = TRUE AND is_fake = FALSE) as leaves,
                    COUNT(*) FILTER (WHERE is_fake = TRUE) as fakes,
                    (COUNT(*) - COUNT(*) FILTER (WHERE is_left = TRUE AND is_fake = FALSE) - COUNT(*) FILTER (WHERE is_fake = TRUE)) as net
                FROM invite_joins_ledger
                WHERE guild_id = $1 AND inviter_id IS NOT NULL AND inviter_id <> joined_user_id AND source_type = 'invite' AND joined_at >= $2
                GROUP BY inviter_id
                ORDER BY net DESC, regular DESC, user_id ASC
                LIMIT $3 OFFSET $4
                """,
                guild_id,
                since_dt,
                limit,
                offset,
            )
        else:
            rows = await self.pool.fetch(
                """
                SELECT user_id, regular, leaves, fakes, (regular - leaves - fakes) as net
                FROM member_invites
                WHERE guild_id = $1 AND regular > 0
                ORDER BY net DESC, regular DESC, user_id ASC
                LIMIT $2 OFFSET $3
                """,
                guild_id,
                limit,
                offset,
            )
        return [
            {
                "user_id": row["user_id"],
                "regular": int(row["regular"]),
                "leaves": int(row["leaves"]),
                "fakes": int(row["fakes"]),
                "net": int(row["net"]),
            }
            for row in rows
        ]

    async def get_total_recruiters_count(self, guild_id: int, since_dt: Optional[datetime] = None) -> int:
        """Count total members with at least 1 regular invite."""
        if since_dt:
            row = await self.pool.fetchrow(
                """
                SELECT COUNT(DISTINCT inviter_id) as count
                FROM invite_joins_ledger
                WHERE guild_id = $1 AND inviter_id IS NOT NULL AND inviter_id <> joined_user_id AND source_type = 'invite' AND joined_at >= $2
                """,
                guild_id,
                since_dt,
            )
        else:
            row = await self.pool.fetchrow(
                "SELECT COUNT(*) as count FROM member_invites WHERE guild_id = $1 AND regular > 0",
                guild_id,
            )
        return int(row["count"]) if row else 0

    async def get_guild_vanity_join_count(self, guild_id: int, since_dt: Optional[datetime] = None) -> int:
        """Count total joins attributed to the vanity URL."""
        if since_dt:
            row = await self.pool.fetchrow(
                "SELECT COUNT(*) as count FROM invite_joins_ledger WHERE guild_id = $1 AND source_type = 'vanity' AND joined_at >= $2",
                guild_id,
                since_dt,
            )
        else:
            row = await self.pool.fetchrow(
                "SELECT COUNT(*) as count FROM invite_joins_ledger WHERE guild_id = $1 AND source_type = 'vanity'",
                guild_id,
            )
        return int(row["count"]) if row else 0

    async def get_user_invite_codes_summary(self, guild_id: int, user_id: int) -> List[Dict[str, Any]]:
        """Fetch all invite codes used under this user and their join counts."""
        rows = await self.pool.fetch(
            """
            SELECT
                COALESCE(invite_code, 'Unknown') as code,
                COUNT(*) as uses,
                COUNT(*) FILTER (WHERE is_fake = TRUE) as fakes,
                COUNT(*) FILTER (WHERE is_left = TRUE) as leaves,
                MIN(joined_at) as first_used,
                MAX(joined_at) as last_used
            FROM invite_joins_ledger
            WHERE guild_id = $1 AND inviter_id = $2 AND source_type = 'invite'
            GROUP BY invite_code
            ORDER BY uses DESC, last_used DESC
            """,
            guild_id,
            user_id,
        )
        return [
            {
                "code": r["code"],
                "uses": int(r["uses"]),
                "fakes": int(r["fakes"]),
                "leaves": int(r["leaves"]),
                "first_used": r["first_used"],
                "last_used": r["last_used"],
            }
            for r in rows
        ]

    async def get_all_guild_recruiters(self, guild_id: int) -> List[int]:
        """Fetch all unique recruiter user IDs in a guild."""
        rows = await self.pool.fetch(
            "SELECT user_id FROM member_invites WHERE guild_id = $1 AND regular > 0",
            guild_id,
        )
        return [r["user_id"] for r in rows]

    async def get_all_recruiter_stats(self, guild_id: int) -> Dict[int, int]:
        """Fetch dictionary of user_id -> net invites for all recruiters in the guild."""
        rows = await self.pool.fetch(
            """
            SELECT user_id, (regular - leaves - fakes) as net
            FROM member_invites
            WHERE guild_id = $1
            """,
            guild_id,
        )
        return {r["user_id"]: int(r["net"]) for r in rows}

    async def get_user_prior_join(self, guild_id: int, user_id: int) -> Optional[asyncpg.Record]:
        """Fetch the latest prior join record for a user in the guild."""
        return await self.pool.fetchrow(
            """
            SELECT id, inviter_id, source_type, is_fake
            FROM invite_joins_ledger
            WHERE guild_id = $1 AND joined_user_id = $2
            ORDER BY joined_at DESC
            LIMIT 1
            """,
            guild_id,
            user_id,
        )

    async def has_user_joined_before(self, guild_id: int, user_id: int) -> bool:
        """Check if user has a prior record in the guild's join ledger."""
        row = await self.pool.fetchrow(
            "SELECT 1 FROM invite_joins_ledger WHERE guild_id = $1 AND joined_user_id = $2 LIMIT 1",
            guild_id,
            user_id,
        )
        return row is not None

    async def record_member_join(
        self,
        guild_id: int,
        joined_user_id: int,
        inviter_id: Optional[int],
        invite_code: Optional[str],
        source_type: str = "invite",
        is_fake: bool = False,
        fake_reason: Optional[str] = None,
        is_rejoin: bool = False,
    ) -> None:
        """Record a member join in the immutable ledger and update inviter counts."""
        # 1. Insert into ledger
        await self.pool.execute(
            """
            INSERT INTO invite_joins_ledger (
                guild_id, joined_user_id, inviter_id, invite_code,
                source_type, is_fake, fake_reason, is_rejoin, joined_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NOW())
            """,
            guild_id,
            joined_user_id,
            inviter_id,
            invite_code,
            source_type,
            is_fake,
            fake_reason,
            is_rejoin,
        )

        # 2. Update inviter stats if attributed to a valid human inviter
        if inviter_id and inviter_id != joined_user_id and source_type == "invite":
            fake_inc = 1 if is_fake else 0
            await self.pool.execute(
                """
                INSERT INTO member_invites (guild_id, user_id, regular, leaves, fakes, updated_at)
                VALUES ($1, $2, 1, 0, $3, NOW())
                ON CONFLICT (guild_id, user_id) DO UPDATE SET
                    regular = member_invites.regular + 1,
                    fakes = member_invites.fakes + $3,
                    updated_at = NOW()
                """,
                guild_id,
                inviter_id,
                fake_inc,
            )

    async def record_member_leave(self, guild_id: int, joined_user_id: int) -> Optional[int]:
        """
        Record a member leave: marks latest active ledger row as left and increments inviter's leave count.
        Returns inviter_id if one was found.
        """
        # Find latest active join record
        row = await self.pool.fetchrow(
            """
            SELECT id, inviter_id, source_type, is_fake
            FROM invite_joins_ledger
            WHERE guild_id = $1 AND joined_user_id = $2 AND is_left = FALSE
            ORDER BY joined_at DESC
            LIMIT 1
            """,
            guild_id,
            joined_user_id,
        )
        if not row:
            return None

        ledger_id = row["id"]
        inviter_id = row["inviter_id"]
        source_type = row["source_type"]
        is_fake = bool(row["is_fake"])

        # Mark ledger row as left
        await self.pool.execute(
            "UPDATE invite_joins_ledger SET is_left = TRUE, left_at = NOW() WHERE id = $1",
            ledger_id,
        )

        # Increment leaves count for the inviter ONLY if the join was NOT fake (prevents double deduction)
        if inviter_id and source_type == "invite" and not is_fake:
            await self.pool.execute(
                """
                UPDATE member_invites
                SET leaves = leaves + 1, updated_at = NOW()
                WHERE guild_id = $1 AND user_id = $2
                """,
                guild_id,
                inviter_id,
            )
            return inviter_id

        return None

    async def record_guild_member_count(self, guild_id: int, member_count: int) -> None:
        """Store the member count only when it changed since the last stored value (hour buckets). Readers treat the
        series as steps: a value holds until the next row."""
        await self.pool.execute(
            """
            INSERT INTO guild_member_count_history (guild_id, member_count, recorded_at)
            SELECT $1, $2, date_trunc('hour', NOW())
            WHERE COALESCE((SELECT member_count FROM guild_member_count_history WHERE guild_id = $1
                            ORDER BY recorded_at DESC LIMIT 1), -1) <> $2
            ON CONFLICT (guild_id, recorded_at) DO UPDATE SET member_count = EXCLUDED.member_count
            """,
            guild_id,
            member_count,
        )

    async def get_guild_member_count_history(
        self,
        guild_id: int,
        since_dt: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Member count changes for graphs, oldest first. With `since_dt`, the value in force at that moment comes
        first (stamped `since_dt`), so a quiet range still has a starting point."""
        rows = await self.pool.fetch(
            """
            (SELECT member_count, $2::timestamptz AS recorded_at FROM guild_member_count_history
             WHERE guild_id = $1 AND $2::timestamptz IS NOT NULL AND recorded_at < $2
             ORDER BY recorded_at DESC LIMIT 1)
            UNION ALL
            (SELECT member_count, recorded_at FROM guild_member_count_history
             WHERE guild_id = $1 AND ($2::timestamptz IS NULL OR recorded_at >= $2))
            ORDER BY recorded_at ASC
            """,
            guild_id,
            since_dt,
        )
        return [dict(r) for r in rows]

    async def get_user_invite_history(
        self,
        guild_id: int,
        user_id: int,
        since_dt: Optional[datetime] = None,
    ) -> List[asyncpg.Record]:
        """Fetch joins and leaves attributed to a specific inviter for time-series graphing."""
        if since_dt:
            return await self.pool.fetch(
                """
                SELECT is_fake, is_left, joined_at, left_at
                FROM invite_joins_ledger
                WHERE guild_id = $1 AND inviter_id = $2 AND joined_at >= $3
                ORDER BY joined_at ASC
                """,
                guild_id,
                user_id,
                since_dt,
            )
        return await self.pool.fetch(
            """
            SELECT is_fake, is_left, joined_at, left_at
            FROM invite_joins_ledger
            WHERE guild_id = $1 AND inviter_id = $2
            ORDER BY joined_at ASC
            """,
            guild_id,
            user_id,
        )

    async def get_guild_invite_analytics(
        self,
        guild_id: int,
        since_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Fetch high-level server invite analytics with accurate departure filtering."""
        if since_dt:
            row = await self.pool.fetchrow(
                """
                SELECT
                    COUNT(*) FILTER (WHERE joined_at >= $2) as total_joins,
                    COUNT(*) FILTER (WHERE is_fake = TRUE AND joined_at >= $2) as total_fakes,
                    COUNT(*) FILTER (WHERE is_left = TRUE AND left_at >= $2) as total_leaves,
                    COUNT(*) FILTER (WHERE source_type = 'vanity' AND joined_at >= $2) as vanity_joins,
                    COUNT(DISTINCT inviter_id) FILTER (WHERE inviter_id IS NOT NULL AND joined_at >= $2) as active_recruiters
                FROM invite_joins_ledger
                WHERE guild_id = $1
                """,
                guild_id,
                since_dt,
            )
        else:
            row = await self.pool.fetchrow(
                """
                SELECT
                    COUNT(*) as total_joins,
                    COUNT(*) FILTER (WHERE is_fake = TRUE) as total_fakes,
                    COUNT(*) FILTER (WHERE is_left = TRUE) as total_leaves,
                    COUNT(*) FILTER (WHERE source_type = 'vanity') as vanity_joins,
                    COUNT(DISTINCT inviter_id) FILTER (WHERE inviter_id IS NOT NULL) as active_recruiters
                FROM invite_joins_ledger
                WHERE guild_id = $1
                """,
                guild_id,
            )
        if not row:
            return {
                "total_joins": 0,
                "total_fakes": 0,
                "total_leaves": 0,
                "net_growth": 0,
                "vanity_joins": 0,
                "active_recruiters": 0,
            }

        t_joins = int(row["total_joins"] or 0)
        t_fakes = int(row["total_fakes"] or 0)
        t_leaves = int(row["total_leaves"] or 0)
        return {
            "total_joins": t_joins,
            "total_fakes": t_fakes,
            "total_leaves": t_leaves,
            "net_growth": t_joins - t_leaves,
            "vanity_joins": int(row["vanity_joins"] or 0),
            "active_recruiters": int(row["active_recruiters"] or 0),
        }

    # --- Guild Voice Message Transcription Settings ---
    async def get_guild_transcribe_setting(self, guild_id: int) -> bool:
        """Fetch whether auto-transcription of voice messages is enabled for the guild."""
        row = await self.pool.fetchrow(
            "SELECT enabled FROM guild_transcribe_settings WHERE guild_id = $1",
            guild_id,
        )
        return row["enabled"] if row is not None else True

    async def set_guild_transcribe_setting(self, guild_id: int, enabled: bool) -> None:
        """Update auto-transcription setting for the guild."""
        await self.pool.execute(
            """
            INSERT INTO guild_transcribe_settings (guild_id, enabled, updated_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT (guild_id) DO UPDATE SET enabled = $2, updated_at = NOW()
            """,
            guild_id,
            enabled,
        )
        try:
            from utils.config_cache import ConfigCacheManager
            ConfigCacheManager.clear_api_cache(guild_id)
        except Exception:
            pass

