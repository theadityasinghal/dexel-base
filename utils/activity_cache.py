from __future__ import annotations

import asyncio
import collections
import time
from datetime import datetime, date, timedelta, timezone
from typing import Dict, Set, List, Tuple, Any, Optional
import logging

logger = logging.getLogger("dexel.activity_cache")


def point_weight(source: str) -> float:
    """Base point value per raw event (1.0 pt per message, 0.2 pt per VC minute)."""
    if source == "message":
        return 1.0
    elif source == "voice":
        return 0.2
    return 1.0


# Leaderboards, profiles, graphs and role checks can look back at most this many full UTC days (plus today).
# Daily rollups are kept and loaded for that horizon (governance: user_activity_daily 366 days).
ACTIVITY_MAX_DAYS = 365
# Hourly rollups are only used to draw short graphs at hour resolution.
HOURLY_KEEP_DAYS = 15


def clamp_days(days: Any) -> int:
    """Any requested range, bounded to what Dexel keeps (1 to ACTIVITY_MAX_DAYS)."""
    try:
        value = int(days)
    except (TypeError, ValueError):
        value = 7
    return max(1, min(ACTIVITY_MAX_DAYS, value))


def window_start(days: int, today: Optional[date] = None) -> date:
    """First UTC day of an N-day window: the N full UTC days before today, plus today so far. The window never
    holds less than N days, so nobody near a tier threshold drops out of it at midnight."""
    today = today or datetime.now(timezone.utc).date()
    return today - timedelta(days=clamp_days(days))


def _counter_tree() -> Any:
    return collections.defaultdict(lambda: collections.defaultdict(lambda: collections.defaultdict(collections.Counter)))


class ActivityCacheManager:
    """In-memory copy of activity points, settings, role tiers and blacklists.

    Points are stored per day (the source of every window) and per hour (short graphs only). Windows are whole UTC
    days: `days=7` is the 7 full days before today plus today so far, the same on every path."""

    def __init__(self) -> None:
        self._is_loaded: bool = False
        # True once the startup load finished. Per server, `is_guild_ready` must also be true before anything removes
        # roles based on points; otherwise a server that was not loaded looks like everyone has 0 points.
        self.is_ready: bool = False
        self.loaded_guilds: Set[int] = set()
        self._load_lock = asyncio.Lock()
        # Leaderboard calculation TTL cache: (guild_id, days, source) -> (timestamp, results)
        self._leaderboard_cache: Dict[Tuple[int, int, str], Tuple[float, List[Tuple[int, Dict[str, float], float]]]] = {}

        # {guild_id: {user_id: {hour_datetime (naive UTC): Counter({'message': pts, 'voice': pts})}}}
        self.hourly_points: Dict[int, Dict[int, Dict[datetime, collections.Counter]]] = _counter_tree()
        # {guild_id: {user_id: {day: Counter({'message': pts, 'voice': pts})}}}
        self.daily_points: Dict[int, Dict[int, Dict[date, collections.Counter]]] = _counter_tree()
        # Events: rewarded messages (at most one a minute) and eligible voice minutes, separate from points.
        self.hourly_events: Dict[int, Dict[int, Dict[datetime, collections.Counter]]] = _counter_tree()
        self.daily_events: Dict[int, Dict[int, Dict[date, collections.Counter]]] = _counter_tree()

        # Set of user IDs who have opted out of activity tracking (Privacy)
        self.opted_out_users: Set[int] = set()

        # {guild_id: {"enabled": bool, "activity_window_days": int, "remove_old_roles": bool, "notify_dm": bool, "notify_dedicated_channel": bool, "notify_current_channel": bool, "dedicated_channel_id": Optional[int], "role_gain_message": str}}
        self.guild_settings: Dict[int, Dict[str, Any]] = collections.defaultdict(
            lambda: {
                "enabled": False,
                "activity_window_days": 7,
                "remove_old_roles": False,
                "notify_dm": True,
                "notify_dedicated_channel": False,
                "notify_current_channel": False,
                "dedicated_channel_id": None,
                "role_gain_message": "{user} reached the **{role}** activity tier in **{server}** with **{points}** points!",
            }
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

    def _stores(self) -> Tuple[Any, ...]:
        return (self.hourly_points, self.daily_points, self.hourly_events, self.daily_events)

    def is_guild_ready(self, guild_id: int) -> bool:
        return self.is_ready and guild_id in self.loaded_guilds

    def is_user_opted_out(self, user_id: int) -> bool:
        """Check if a user has opted out of activity tracking."""
        return user_id in self.opted_out_users

    def opt_out_user(self, user_id: int) -> None:
        """Alias for set_user_opt_out(user_id, True) with immediate memory purge for privacy/GDPR."""
        self.set_user_opt_out(user_id, True)

    def forget_user(self, user_id: int) -> None:
        """Drop a user's in-memory points after a data erasure. Unlike an opt-out, tracking may resume later."""
        for store in self._stores():
            for g_id in list(store.keys()):
                store[g_id].pop(user_id, None)
        self.invalidate_leaderboard_cache()

    def forget_guild(self, guild_id: int) -> None:
        """Drop a server's points from memory (Dexel left, or Activity was turned off). The database keeps them."""
        for store in self._stores():
            store.pop(guild_id, None)
        self.loaded_guilds.discard(guild_id)
        self.invalidate_leaderboard_cache(guild_id)

    def set_user_opt_out(self, user_id: int, opted_out: bool) -> None:
        """Update a user's activity tracking opt-out status and purge in-memory data if opted out."""
        if opted_out:
            self.opted_out_users.add(user_id)
            for store in self._stores():
                for g_id in list(store.keys()):
                    store[g_id].pop(user_id, None)
        else:
            self.opted_out_users.discard(user_id)
        self.invalidate_leaderboard_cache()

    def get_settings(self, guild_id: int) -> Dict[str, Any]:
        return self.guild_settings[guild_id]

    def set_guild_settings(self, guild_id: int, cfg: Dict[str, Any]) -> None:
        """Replace a guild's settings from `db.get_module_config("activity", ...)` (fields + enabled)."""
        settings = dict(self.guild_settings[guild_id])
        for key in settings:
            if key in cfg:
                settings[key] = cfg[key]
        self.guild_settings[guild_id] = settings
        self.invalidate_leaderboard_cache(guild_id)

    def get_effective_multiplier(
        self,
        guild_id: int,
        channel_id: Optional[int] = None,
        member: Optional[Any] = None,
        source: str = "text",
        parent_channel_id: Optional[int] = None,
        category_id: Optional[int] = None,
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
        applied_channels = set()
        if channel_id and channel_id in mults["channels"]:
            chan_mult *= mults["channels"][channel_id]
            applied_channels.add(channel_id)
        if parent_channel_id and parent_channel_id in mults["channels"] and parent_channel_id not in applied_channels:
            chan_mult *= mults["channels"][parent_channel_id]
            applied_channels.add(parent_channel_id)
        if category_id and category_id in mults["channels"] and category_id not in applied_channels:
            chan_mult *= mults["channels"][category_id]
            applied_channels.add(category_id)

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
        count: int = 1,
    ) -> None:
        """Add points and one event to the hour and day buckets (timestamps are converted to UTC)."""
        if timestamp.tzinfo is not None:
            dt_utc = timestamp.astimezone(timezone.utc).replace(tzinfo=None)
        else:
            dt_utc = timestamp
        hour_bucket = dt_utc.replace(minute=0, second=0, microsecond=0)
        day_bucket = dt_utc.date()
        self.hourly_points[guild_id][user_id][hour_bucket][source] += points
        self.daily_points[guild_id][user_id][day_bucket][source] += points
        self.hourly_events[guild_id][user_id][hour_bucket][source] += count
        self.daily_events[guild_id][user_id][day_bucket][source] += count

    def _window_sum(self, store: Any, guild_id: int, user_id: int, days: int) -> collections.Counter:
        start = window_start(days)
        totals: collections.Counter = collections.Counter()
        for day, counter in store[guild_id].get(user_id, {}).items():
            if day >= start:
                totals.update(counter)
        return totals

    def get_user_points_breakdown(self, guild_id: int, user_id: int, days: int) -> Dict[str, float]:
        """Points per source ('message', 'voice') over the last `days` whole UTC days."""
        if self.is_user_opted_out(user_id):
            return {}
        return dict(self._window_sum(self.daily_points, guild_id, user_id, days))

    def get_user_events_breakdown(self, guild_id: int, user_id: int, days: int) -> Dict[str, int]:
        """Rewarded messages and voice minutes over the last `days` whole UTC days."""
        if self.is_user_opted_out(user_id):
            return {}
        return {k: int(v) for k, v in self._window_sum(self.daily_events, guild_id, user_id, days).items()}

    def get_user_total_points(self, guild_id: int, user_id: int, days: int) -> float:
        """Returns total points for user in guild over `days`."""
        return sum(self.get_user_points_breakdown(guild_id, user_id, days).values())

    def get_guild_leaderboard(
        self, guild_id: int, days: int, source: str = "combined"
    ) -> List[Tuple[int, Dict[str, float], float]]:
        """Sorted (user_id, {'message': pts, 'voice': pts}, score) over the last `days` whole UTC days (60 s cache)."""
        days = clamp_days(days)
        cache_key = (guild_id, days, source)
        now_mono = time.monotonic()
        cached = self._leaderboard_cache.get(cache_key)
        if cached and now_mono - cached[0] < 60.0:
            return cached[1]

        start = window_start(days)
        results = []
        for uid, udata in self.daily_points.get(guild_id, {}).items():
            if self.is_user_opted_out(uid):
                continue
            msg_pts = 0.0
            vc_pts = 0.0
            for day, counter in udata.items():
                if day >= start:
                    msg_pts += counter.get("message", 0.0)
                    vc_pts += counter.get("voice", 0.0)
            score = msg_pts if source == "text" else vc_pts if source == "voice" else msg_pts + vc_pts
            if score > 0:
                results.append((uid, {"message": msg_pts, "voice": vc_pts}, score))

        results.sort(key=lambda x: (x[2], x[1].get("message", 0.0), -x[0]), reverse=True)
        self._leaderboard_cache[cache_key] = (now_mono, results)
        return results

    def invalidate_leaderboard_cache(self, guild_id: Optional[int] = None) -> None:
        """Invalidate in-memory leaderboard cache for a guild or all guilds."""
        if guild_id is None:
            self._leaderboard_cache.clear()
        else:
            to_del = [k for k in self._leaderboard_cache.keys() if k[0] == guild_id]
            for k in to_del:
                self._leaderboard_cache.pop(k, None)

    def get_bucketed_points(
        self, guild_id: int, user_id: int, bucket_type: str = "day"
    ) -> Dict[Any, collections.Counter]:
        if bucket_type == "hour":
            return self.hourly_points[guild_id].get(user_id, {})
        return self.daily_points[guild_id].get(user_id, {})

    def evict_expired(self, max_hourly_days: int = HOURLY_KEEP_DAYS + 1, max_daily_days: int = ACTIVITY_MAX_DAYS + 1) -> None:
        """Prune stale buckets from memory to prevent unbounded RAM growth."""
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        cutoffs = (
            (self.hourly_points, now_utc - timedelta(days=max_hourly_days)),
            (self.hourly_events, now_utc - timedelta(days=max_hourly_days)),
            (self.daily_points, (now_utc - timedelta(days=max_daily_days)).date()),
            (self.daily_events, (now_utc - timedelta(days=max_daily_days)).date()),
        )
        for store, cutoff in cutoffs:
            for g_id in list(store.keys()):
                g_data = store[g_id]
                for u_id in list(g_data.keys()):
                    u_data = g_data[u_id]
                    for bucket in [b for b in u_data if b < cutoff]:
                        del u_data[bucket]
                    if not u_data:
                        del g_data[u_id]
                if not g_data:
                    del store[g_id]

    async def load_from_db(self, db_manager: Any, force: bool = False) -> None:
        """
        Populate memory cache from Supabase database tables with idempotent reload guard.
        is_ready is False for the whole load and only set once every rollup is in memory;
        a failed load leaves the cache not-ready so the next call retries.
        """
        async with self._load_lock:
            if self._is_loaded and not force:
                logger.info("Activity cache is already loaded from database, skipping redundant load.")
                return
            self.is_ready = False
            try:
                await self._load_from_db_unlocked(db_manager)
            except Exception:
                self._is_loaded = False
                raise
            self._is_loaded = True
            self.is_ready = True

    async def _load_from_db_unlocked(self, db_manager: Any) -> None:
        logger.info("Loading activity settings and rollups from database into cache...")

        # Reset dictionaries on reload to prevent point duplication (Issue 1.1)
        for store in self._stores():
            store.clear()
        self.loaded_guilds.clear()
        self._leaderboard_cache.clear()

        # Load privacy opt-outs
        if hasattr(db_manager, "pool"):
            try:
                opt_rows = await db_manager.pool.fetch(
                    "SELECT user_id FROM user_settings WHERE activity_tracking_opt_out = TRUE"
                )
                for r in opt_rows:
                    self.opted_out_users.add(r["user_id"])
            except Exception as e:
                logger.warning(f"Could not load activity opt-outs: {e}")

        # Load guild settings
        settings_rows = await db_manager.load_all_guild_activity_settings()
        for r in settings_rows:
            role_msg = r["role_gain_message"] or "{user} reached the **{role}** activity tier in **{server}** with **{points}** points!"
            if role_msg == "{user} reached the **{role}** activity tier with **{points}** points!":
                role_msg = "{user} reached the **{role}** activity tier in **{server}** with **{points}** points!"
            self.guild_settings[r["guild_id"]] = {
                "enabled": bool(r["enabled"]) if r.get("enabled") is not None else False,
                "activity_window_days": r["activity_window_days"] or 7,
                "remove_old_roles": bool(r["remove_old_roles"]),
                "notify_dm": r["notify_dm"] if r["notify_dm"] is not None else True,
                "notify_dedicated_channel": bool(r["notify_dedicated_channel"]),
                "notify_current_channel": bool(r["notify_current_channel"]),
                "dedicated_channel_id": r["dedicated_channel_id"],
                "role_gain_message": role_msg,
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

        # Points: every server where Activity is on, the whole supported horizon.
        active_guild_ids = {g_id for g_id, s in self.guild_settings.items() if s.get("enabled")}
        hourly_rows = await db_manager.load_activity_hourly_rollups(days=HOURLY_KEEP_DAYS)
        daily_rows = await db_manager.load_activity_daily_rollups(days=ACTIVITY_MAX_DAYS)
        self._ingest(hourly_rows, daily_rows, active_guild_ids)
        self.loaded_guilds |= active_guild_ids

        logger.info(
            f"Loaded activity cache: {len(self.guild_settings)} guild settings, "
            f"{len(hourly_rows)} hourly rollups, {len(daily_rows)} daily rollups."
        )

    def _ingest(self, hourly_rows: Any, daily_rows: Any, guild_ids: Set[int]) -> None:
        for r in hourly_rows:
            g_id, u_id = r["guild_id"], r["user_id"]
            if g_id not in guild_ids or u_id in self.opted_out_users:
                continue
            hour_dt = r["hour"]
            if hour_dt.tzinfo is not None:
                hour_dt = hour_dt.astimezone(timezone.utc).replace(tzinfo=None)
            hour_dt = hour_dt.replace(minute=0, second=0, microsecond=0)
            self.hourly_points[g_id][u_id][hour_dt][r["source"]] += r["points"]
            self.hourly_events[g_id][u_id][hour_dt][r["source"]] += r.get("count") or 0
        for r in daily_rows:
            g_id, u_id = r["guild_id"], r["user_id"]
            if g_id not in guild_ids or u_id in self.opted_out_users:
                continue
            day_val = r["day"].date() if isinstance(r["day"], datetime) else r["day"]
            self.daily_points[g_id][u_id][day_val][r["source"]] += r["points"]
            self.daily_events[g_id][u_id][day_val][r["source"]] += r.get("count") or 0

    async def load_guild(self, db_manager: Any, guild_id: int) -> None:
        """(Re)load one server's points: when Activity is turned on, or Dexel re-joins a server it left recently.
        Until this finishes the server is not ready, so the role audit leaves its roles alone."""
        self.loaded_guilds.discard(guild_id)
        hourly_rows = await db_manager.load_activity_hourly_rollups(days=HOURLY_KEEP_DAYS, guild_id=guild_id)
        daily_rows = await db_manager.load_activity_daily_rollups(days=ACTIVITY_MAX_DAYS, guild_id=guild_id)
        for store in self._stores():
            store.pop(guild_id, None)
        self._ingest(hourly_rows, daily_rows, {guild_id})
        self.loaded_guilds.add(guild_id)
        self.invalidate_leaderboard_cache(guild_id)


activity_cache = ActivityCacheManager()
