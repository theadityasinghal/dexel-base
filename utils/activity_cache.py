from __future__ import annotations

import collections
from datetime import datetime, date, timedelta, timezone
from typing import Dict, Set, List, Tuple, Any, Optional
import logging

logger = logging.getLogger("dexel.activity_cache")


def point_weight(source: str) -> float:
    if source == "message":
        return 1.0
    elif source == "voice":
        return 0.2
    return 1.0


class ActivityCacheManager:
    """In-memory rolling window cache for user points, settings, role tiers, and blacklists."""

    def __init__(self) -> None:
        # {guild_id: {user_id: {hour_datetime: Counter({'message': points, 'voice': points})}}}
        self.hourly_points: Dict[int, Dict[int, Dict[datetime, collections.Counter]]] = collections.defaultdict(
            lambda: collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
        )
        # {guild_id: {user_id: {day_date: Counter({'message': points, 'voice': points})}}}
        self.daily_points: Dict[int, Dict[int, Dict[date, collections.Counter]]] = collections.defaultdict(
            lambda: collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
        )
        # {guild_id: {user_id: {month_date: Counter({'message': points, 'voice': points})}}}
        self.monthly_points: Dict[int, Dict[int, Dict[date, collections.Counter]]] = collections.defaultdict(
            lambda: collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
        )

        # {guild_id: {"activity_window_days": int, "remove_old_roles": bool}}
        self.guild_settings: Dict[int, Dict[str, Any]] = collections.defaultdict(
            lambda: {"activity_window_days": 7, "remove_old_roles": False}
        )

        # {guild_id: {role_id: required_points}}
        self.role_tiers: Dict[int, Dict[int, int]] = collections.defaultdict(dict)

        # {guild_id: {"channels": set(), "text_roles": set(), "vc_roles": set()}}
        self.blacklists: Dict[int, Dict[str, Set[int]]] = collections.defaultdict(
            lambda: {"channels": set(), "text_roles": set(), "vc_roles": set()}
        )

        # {guild_id: {"channels": {channel_id: float}, "roles": {role_id: float}, "text": float, "voice": float, "base": float}}
        self.multipliers: Dict[int, Dict[str, Any]] = collections.defaultdict(
            lambda: {"channels": {}, "roles": {}, "text": 1.0, "voice": 1.0, "base": 1.0}
        )

    def get_settings(self, guild_id: int) -> Dict[str, Any]:
        return self.guild_settings[guild_id]

    def get_effective_multiplier(
        self,
        guild_id: int,
        channel_id: Optional[int] = None,
        member: Optional[Any] = None,
        source: str = "text",
    ) -> float:
        mults = self.multipliers[guild_id]
        base_mult = mults.get("base", 1.0)

        if source in ("text", "message"):
            src_mult = mults.get("text", 1.0)
        elif source == "voice":
            src_mult = mults.get("voice", 1.0)
        else:
            src_mult = 1.0

        chan_mult = 1.0
        if channel_id and channel_id in mults["channels"]:
            chan_mult = mults["channels"][channel_id]

        role_mult = 1.0
        if member and hasattr(member, "roles"):
            role_mults = [
                mults["roles"][r.id]
                for r in member.roles
                if r.id in mults["roles"]
            ]
            if role_mults:
                role_mult = max(role_mults)

        effective = base_mult * src_mult * role_mult * chan_mult
        return min(50.0, max(0.1, effective))

    def add_point(
        self,
        guild_id: int,
        user_id: int,
        source: str,
        timestamp: datetime,
        points: float = 1.0,
    ) -> None:
        """Cache point addition across hourly, daily, and monthly buckets."""
        if timestamp.tzinfo is not None:
            dt_utc = timestamp.astimezone(timezone.utc).replace(tzinfo=None)
        else:
            dt_utc = timestamp

        hour_bucket = dt_utc.replace(minute=0, second=0, microsecond=0)
        day_bucket = dt_utc.date()
        month_bucket = dt_utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0).date()

        self.hourly_points[guild_id][user_id][hour_bucket][source] += points
        self.daily_points[guild_id][user_id][day_bucket][source] += points
        self.monthly_points[guild_id][user_id][month_bucket][source] += points

    def get_user_points_breakdown(
        self, guild_id: int, user_id: int, days: int
    ) -> Dict[str, float]:
        """Returns dict of point sources to raw units (e.g., {'message': count, 'voice': minutes}) in window."""
        cutoff_dt = datetime.utcnow() - timedelta(days=days)

        totals: collections.Counter = collections.Counter()

        # Decide bucket type
        if days <= 15:
            # Hourly bucket
            user_data = self.hourly_points[guild_id].get(user_id, {})
            for bucket_dt, counter in user_data.items():
                if bucket_dt >= cutoff_dt:
                    for src, count in counter.items():
                        totals[src] += count
        elif days <= 365:
            # Daily bucket
            cutoff_date = cutoff_dt.date()
            user_data = self.daily_points[guild_id].get(user_id, {})
            for bucket_date, counter in user_data.items():
                if bucket_date >= cutoff_date:
                    for src, count in counter.items():
                        totals[src] += count
        else:
            # Monthly bucket
            cutoff_date = cutoff_dt.replace(day=1).date()
            user_data = self.monthly_points[guild_id].get(user_id, {})
            for bucket_date, counter in user_data.items():
                if bucket_date >= cutoff_date:
                    for src, count in counter.items():
                        totals[src] += count

        return dict(totals)

    def get_user_total_points(self, guild_id: int, user_id: int, days: int) -> float:
        """Returns total weighted points for user in guild over `days`."""
        breakdown = self.get_user_points_breakdown(guild_id, user_id, days)
        return sum(point_weight(src) * val for src, val in breakdown.items())

    def get_guild_leaderboard(
        self, guild_id: int, days: int, source: str = "combined"
    ) -> List[Tuple[int, Dict[str, float], float]]:
        """Returns sorted list of (user_id, breakdown_dict, sort_score)."""
        user_ids = set(self.hourly_points[guild_id].keys()) | set(self.daily_points[guild_id].keys())
        results = []
        for uid in user_ids:
            breakdown = self.get_user_points_breakdown(guild_id, uid, days)
            if source == "text":
                score = breakdown.get("message", 0.0) * point_weight("message")
            elif source == "voice":
                score = breakdown.get("voice", 0.0) * point_weight("voice")
            else:
                score = sum(point_weight(src) * val for src, val in breakdown.items())

            if score > 0:
                results.append((uid, breakdown, score))
        results.sort(key=lambda x: x[2], reverse=True)
        return results

    def get_bucketed_points(
        self, guild_id: int, user_id: int, bucket_type: str = "day"
    ) -> Dict[Any, collections.Counter]:
        if bucket_type == "hour":
            return self.hourly_points[guild_id].get(user_id, {})
        elif bucket_type == "month":
            return self.monthly_points[guild_id].get(user_id, {})
        else:
            return self.daily_points[guild_id].get(user_id, {})

    async def load_from_db(self, db_manager: Any) -> None:
        """Populate the in-memory cache from the database tables."""
        logger.info("Loading activity settings and rollups from database into cache...")

        # Load guild settings
        settings_rows = await db_manager.load_all_guild_activity_settings()
        for r in settings_rows:
            self.guild_settings[r["guild_id"]] = {
                "activity_window_days": r["activity_window_days"],
                "remove_old_roles": r["remove_old_roles"],
            }

        # Load role tiers
        role_rows = await db_manager.load_all_activity_role_tiers()
        for r in role_rows:
            self.role_tiers[r["guild_id"]][r["role_id"]] = r["required_points"]

        # Load blacklists
        blacklist_rows = await db_manager.load_all_activity_blacklists()
        for r in blacklist_rows:
            b_type = r["blacklist_type"]
            g_id = r["guild_id"]
            t_id = r["target_id"]
            if b_type == "channel":
                self.blacklists[g_id]["channels"].add(t_id)
            elif b_type == "text_role":
                self.blacklists[g_id]["text_roles"].add(t_id)
            elif b_type == "vc_role":
                self.blacklists[g_id]["vc_roles"].add(t_id)

        # Load multipliers
        multiplier_rows = await db_manager.load_all_activity_multipliers()
        for r in multiplier_rows:
            m_type = r["multiplier_type"]
            g_id = r["guild_id"]
            t_id = r["target_id"]
            val = r["multiplier"]
            if m_type == "channel":
                self.multipliers[g_id]["channels"][t_id] = val
            elif m_type == "role":
                self.multipliers[g_id]["roles"][t_id] = val
            elif m_type in ("text", "voice", "base"):
                self.multipliers[g_id][m_type] = val

        # Load hourly rollups
        hourly_rows = await db_manager.load_activity_hourly_rollups()
        for r in hourly_rows:
            g_id, u_id, source, hour_dt, points = r["guild_id"], r["user_id"], r["source"], r["hour"], r["points"]
            if hour_dt.tzinfo is not None:
                hour_dt = hour_dt.astimezone(timezone.utc).replace(tzinfo=None)
            hour_dt = hour_dt.replace(minute=0, second=0, microsecond=0)
            self.hourly_points[g_id][u_id][hour_dt][source] += points

        # Load daily rollups
        daily_rows = await db_manager.load_activity_daily_rollups()
        for r in daily_rows:
            g_id, u_id, source, day_val, points = r["guild_id"], r["user_id"], r["source"], r["day"], r["points"]
            if isinstance(day_val, datetime):
                day_val = day_val.date()
            self.daily_points[g_id][u_id][day_val][source] += points

        # Load monthly rollups
        monthly_rows = await db_manager.load_activity_monthly_rollups()
        for r in monthly_rows:
            g_id, u_id, source, month_val, points = r["guild_id"], r["user_id"], r["source"], r["month"], r["points"]
            if isinstance(month_val, datetime):
                month_val = month_val.date()
            self.monthly_points[g_id][u_id][month_val][source] += points

        logger.info(
            f"Loaded activity cache: {len(self.guild_settings)} guild settings, "
            f"{len(hourly_rows)} hourly rollups, {len(daily_rows)} daily rollups."
        )



activity_cache = ActivityCacheManager()
