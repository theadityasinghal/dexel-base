"""
tests/test_activity_cache.py — Activity cache readiness (startup race that stripped tier roles).
"""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from utils.activity_cache import ActivityCacheManager

GUILD = 1
USER = 2
ROLE = 3


def _fake_db(daily_gate: asyncio.Event = None, fail_daily: bool = False) -> SimpleNamespace:
    today = datetime.now(timezone.utc).date()

    async def load_daily(days: int = 30, guild_id=None):
        if daily_gate is not None:
            await daily_gate.wait()
        if fail_daily:
            raise RuntimeError("db down")
        return [{"guild_id": GUILD, "user_id": USER, "source": "message", "day": today - timedelta(days=1), "points": 300.0, "count": 300}]

    return SimpleNamespace(
        load_all_guild_activity_settings=AsyncMock(return_value=[{
            "guild_id": GUILD, "enabled": True, "activity_window_days": 29, "remove_old_roles": True,
            "notify_dm": True, "notify_dedicated_channel": False, "notify_current_channel": False,
            "dedicated_channel_id": None, "role_gain_message": None,
        }]),
        load_all_activity_role_tiers=AsyncMock(return_value=[{"guild_id": GUILD, "role_id": ROLE, "required_points": 250}]),
        load_all_activity_blacklists=AsyncMock(return_value=[]),
        load_all_activity_multipliers=AsyncMock(return_value=[]),
        load_activity_hourly_rollups=AsyncMock(return_value=[]),
        load_activity_daily_rollups=load_daily,
    )


def _member_with_tier_role() -> MagicMock:
    role = MagicMock()
    role.id = ROLE
    role.name = "Bishop"
    role.position = 1
    role.managed = False
    role.is_default.return_value = False
    member = MagicMock()
    member.bot = False
    member.id = USER
    member.guild.id = GUILD
    member.guild.me.guild_permissions.manage_roles = True
    member.guild.me.top_role.position = 10
    member.guild.get_role.return_value = role
    member.roles = [role]
    member.remove_roles = AsyncMock()
    member.add_roles = AsyncMock()
    return member


def _bare_cog(activity_mod) -> object:
    cog = activity_mod.Activity.__new__(activity_mod.Activity)
    cog.bot = MagicMock()
    cog.send_dm_notification = AsyncMock()
    cog.role_dm_cooldown = {}
    return cog


class TestActivityCacheReadiness(unittest.IsolatedAsyncioTestCase):
    async def test_not_ready_while_points_are_loading(self):
        """Tiers load before points: the cache must not report ready in between."""
        cache = ActivityCacheManager()
        gate = asyncio.Event()
        task = asyncio.create_task(cache.load_from_db(_fake_db(daily_gate=gate)))
        await asyncio.sleep(0.01)

        self.assertIn(ROLE, cache.role_tiers[GUILD])
        self.assertEqual(cache.get_user_total_points(GUILD, USER, 29), 0)
        self.assertFalse(cache.is_ready)

        gate.set()
        await task
        self.assertTrue(cache.is_ready)
        self.assertEqual(cache.get_user_total_points(GUILD, USER, 29), 300.0)

    async def test_failed_load_stays_not_ready_and_can_retry(self):
        cache = ActivityCacheManager()
        with self.assertRaises(RuntimeError):
            await cache.load_from_db(_fake_db(fail_daily=True))
        self.assertFalse(cache.is_ready)

        await cache.load_from_db(_fake_db())
        self.assertTrue(cache.is_ready)

    async def test_role_evaluation_skips_until_cache_ready(self):
        """Reproduces the 03:54 incident: no role is removed while points are still loading."""
        import cogs.server.activity as activity_mod

        cache = ActivityCacheManager()
        original = activity_mod.activity_cache
        activity_mod.activity_cache = cache
        try:
            gate = asyncio.Event()
            task = asyncio.create_task(cache.load_from_db(_fake_db(daily_gate=gate)))
            await asyncio.sleep(0.01)

            member = _member_with_tier_role()
            cog = _bare_cog(activity_mod)
            await cog.evaluate_member_roles(member)
            member.remove_roles.assert_not_called()

            # Control: the same evaluation without the readiness guard strips the role
            cache.is_ready = True
            cache.loaded_guilds.add(GUILD)
            await cog.evaluate_member_roles(member)
            member.remove_roles.assert_awaited()

            gate.set()
            await task
        finally:
            activity_mod.activity_cache = original


class TestActivityWindows(unittest.IsolatedAsyncioTestCase):
    """Every window is the N full UTC days before today plus today, on every path (no 15/16-day jump, and it never
    shrinks below N days at midnight)."""

    def _cache_with_days(self, offsets):
        cache = ActivityCacheManager()
        today = datetime.now(timezone.utc)
        for back in offsets:
            cache.add_point(GUILD, USER, "message", today - timedelta(days=back), points=1.0)
        return cache

    def test_window_counts_today_and_the_full_days_before(self):
        cache = self._cache_with_days([0, 6, 7, 8])
        self.assertEqual(cache.get_user_total_points(GUILD, USER, 7), 3.0)   # today + 7 full days (0, 6, 7)
        self.assertEqual(cache.get_user_total_points(GUILD, USER, 8), 4.0)
        self.assertEqual(cache.get_user_total_points(GUILD, USER, 1), 1.0)   # today + yesterday (only today has points)

    def test_short_and_long_windows_use_the_same_rule(self):
        cache = self._cache_with_days(range(0, 40))
        for days in (14, 15, 16, 17, 30):
            self.assertEqual(cache.get_user_total_points(GUILD, USER, days), float(days + 1))
            self.assertEqual(cache.get_guild_leaderboard(GUILD, days)[0][2], float(days + 1))

    def test_ranges_are_bounded_to_what_is_kept(self):
        from utils.activity_cache import ACTIVITY_MAX_DAYS, clamp_days
        self.assertEqual(clamp_days(10_000), ACTIVITY_MAX_DAYS)
        self.assertEqual(clamp_days(0), 1)
        self.assertEqual(clamp_days("x"), 7)

    def test_events_are_counted_apart_from_points(self):
        cache = ActivityCacheManager()
        now = datetime.now(timezone.utc)
        cache.add_point(GUILD, USER, "voice", now, points=0.6, count=1)
        cache.add_point(GUILD, USER, "voice", now, points=0.6, count=1)
        self.assertEqual(cache.get_user_events_breakdown(GUILD, USER, 7), {"voice": 2})
        self.assertAlmostEqual(cache.get_user_points_breakdown(GUILD, USER, 7)["voice"], 1.2)

    async def test_per_guild_loading_gates_role_removal(self):
        cache = ActivityCacheManager()
        await cache.load_from_db(_fake_db())
        self.assertTrue(cache.is_guild_ready(GUILD))
        self.assertFalse(cache.is_guild_ready(999))       # not loaded: role audit must wait
        cache.forget_guild(GUILD)
        self.assertFalse(cache.is_guild_ready(GUILD))
        db = _fake_db()
        await cache.load_guild(db, GUILD)
        self.assertTrue(cache.is_guild_ready(GUILD))
        self.assertEqual(cache.get_user_total_points(GUILD, USER, 29), 300.0)

    def test_erasure_forgets_without_opting_out(self):
        cache = self._cache_with_days([0])
        cache.forget_user(USER)
        self.assertEqual(cache.get_user_total_points(GUILD, USER, 7), 0)
        self.assertFalse(cache.is_user_opted_out(USER))

    async def test_opted_out_members_keep_their_roles(self):
        import cogs.server.activity as activity_mod

        cache = ActivityCacheManager()
        cache.is_ready = True
        cache.loaded_guilds.add(GUILD)
        cache.role_tiers[GUILD][ROLE] = 250
        cache.opted_out_users.add(USER)
        original = activity_mod.activity_cache
        activity_mod.activity_cache = cache
        try:
            member = _member_with_tier_role()
            await _bare_cog(activity_mod).evaluate_member_roles(member)
            member.remove_roles.assert_not_called()
        finally:
            activity_mod.activity_cache = original


if __name__ == "__main__":
    unittest.main()
