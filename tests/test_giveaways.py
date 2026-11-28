"""
tests/test_giveaways.py — Pure giveaway rules (cogs/giveaways/logic.py) and card/button state.
"""

import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone

from cogs.giveaways import logic
from cogs.giveaways.giveaway_ui import build_giveaway_view


def params(**kw):
    base = dict(prize="Nitro", duration_s=3600, winner_count=1)
    base.update(kw)
    return logic.GiveawayParams(**base)


class TestDurations(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(logic.parse_duration("1h30m"), timedelta(minutes=90))
        self.assertEqual(logic.parse_duration("-15m"), timedelta(minutes=-15))
        self.assertEqual(logic.parse_duration("+2d"), timedelta(days=2))
        for bad in ("", "abc", "0m", "99999999d", "9" * 40 + "d"):
            self.assertIsNone(logic.parse_duration(bad), bad)


class TestValidation(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(logic.validate_params(params()), [])

    def test_limits(self):
        self.assertTrue(logic.validate_params(params(winner_count=21)))
        self.assertTrue(logic.validate_params(params(duration_s=5)))
        self.assertTrue(logic.validate_params(params(duration_s=91 * 86400)))
        self.assertTrue(logic.validate_params(params(prize="x" * 201)))
        self.assertTrue(logic.validate_params(params(ticket_multipliers={"1": 1})))
        self.assertTrue(logic.validate_params(params(ticket_multipliers={"1": 50})))
        self.assertTrue(logic.validate_params(params(ticket_multipliers={str(i): 2 for i in range(11)})))
        self.assertTrue(logic.validate_params(params(custom_rules=["a"] * 6)))
        self.assertTrue(logic.validate_params(params(min_points=10**7)))
        self.assertTrue(logic.validate_params(params(max_participants=1, winner_count=3)))

    def test_split_or_steal_forces_two(self):
        p = params(giveaway_type=logic.SPLIT_OR_STEAL, winner_count=7)
        self.assertEqual(logic.validate_params(p), [])
        self.assertEqual(p.winner_count, 2)
        self.assertTrue(logic.validate_params(params(giveaway_type=logic.SPLIT_OR_STEAL, decision_s=8 * 86400)))


class TestTicketsAndEligibility(unittest.TestCase):
    def test_highest_bonus_counts(self):
        self.assertEqual(logic.compute_tickets([1, 2, 3], {"2": 3, "3": 5}), (5, "3"))
        self.assertEqual(logic.compute_tickets([9], {"2": 3}), (1, None))

    def test_parse_multipliers_clamps(self):
        self.assertEqual(logic.parse_multipliers('{"1": 1000, "2": 0}'), {"1": 10, "2": 1})

    def test_eligibility(self):
        now = datetime(2026, 1, 31, tzinfo=timezone.utc)
        gaw = {"required_role_id": 5, "blocked_role_id": 6, "min_points": 10, "min_account_age": 7, "min_server_age": 3}
        fails = logic.check_eligibility(gaw, [6], now - timedelta(days=1), None, 0, now)
        self.assertEqual(len(fails), 5)
        ok = logic.check_eligibility(gaw, [5], now - timedelta(days=30), now - timedelta(days=10), 20, now)
        self.assertEqual(ok, [])


class TestDraws(unittest.TestCase):
    def test_order_is_unique_and_excludes(self):
        entries = [(1, 1), (2, 5), (3, 1), (4, 1)]
        order = logic.weighted_order(entries, exclude=[4])
        self.assertEqual(sorted(order), [1, 2, 3])

    def test_weighting(self):
        firsts = Counter(logic.weighted_order([(1, 1), (2, 9)])[0] for _ in range(3000))
        self.assertGreater(firsts[2], firsts[1] * 4)

    def test_split_steal_outcomes(self):
        o = logic.split_steal_outcome
        self.assertEqual(o("split", "split"), "both_split")
        self.assertEqual(o("steal", "split"), "p1_steals")
        self.assertEqual(o("split", "steal"), "p2_steals")
        self.assertEqual(o("steal", "steal"), "both_steal")
        self.assertEqual(o("split", None), "no_decision")

    def test_reroll_plan(self):
        self.assertEqual(logic.reroll_plan([1, 2, 3], [], 3), ([], 3))
        self.assertEqual(logic.reroll_plan([1, 2, 3], [1, 3], 3), ([1, 3], 1))
        self.assertEqual(logic.reroll_plan([1, 2, 3], [9], 3), ([], 3))  # can't keep a non-winner
        self.assertEqual(logic.reroll_plan([1], [], 3), ([], 3))  # fill empty slots


class TestCardButtons(unittest.TestCase):
    def gaw(self, status):
        return {
            "giveaway_id": 7, "guild_id": None, "status": status, "prize": "Nitro", "host_id": 1,
            "winner_count": 1, "ends_at": datetime.now(timezone.utc), "color": 0xFFFFFF,
            "winners": "[]", "giveaway_type": "standard",
        }

    def buttons(self, status):
        view = build_giveaway_view(self.gaw(status), 3)
        return {i.custom_id.split(":")[1]: getattr(i, "item", i) for i in view.walk_children() if getattr(i, "custom_id", None)}

    def test_state_follows_status(self):
        self.assertFalse(self.buttons("active")["enter"].disabled)
        for status in ("paused", "concluding", "decision_pending", "resolving", "ended", "cancelled"):
            self.assertTrue(self.buttons(status)["enter"].disabled, status)
        self.assertFalse(self.buttons("paused")["odds"].disabled)
        self.assertTrue(self.buttons("ended")["odds"].disabled)
        self.assertFalse(self.buttons("ended")["participants"].disabled)

    def test_custom_ids_are_backwards_compatible(self):
        ids = {i.custom_id for i in build_giveaway_view(self.gaw("active"), 0).walk_children() if getattr(i, "custom_id", None)}
        # Old buttons keep their IDs; Manage (gear) is new.
        self.assertEqual(ids, {"gaw:enter:7", "gaw:odds:7", "gaw:participants:7", "gaw:manage:7"})


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Cog service flows with fake DB/bot (no Discord, no Postgres)
# ---------------------------------------------------------------------------
from types import SimpleNamespace  # noqa: E402
from unittest.mock import AsyncMock, MagicMock  # noqa: E402


def _cog_with(db, members):
    from cogs.giveaways.giveaway import Giveaway

    guild = SimpleNamespace(id=1, name="Srv", get_member=lambda uid: SimpleNamespace(id=uid) if uid in members else None,
                            fetch_member=AsyncMock(side_effect=__import__("discord").NotFound(MagicMock(status=404), "gone")))
    channel = MagicMock()
    channel.send = AsyncMock()
    channel.get_partial_message = MagicMock(return_value=SimpleNamespace(edit=AsyncMock()))
    user = SimpleNamespace(send=AsyncMock())
    bot = SimpleNamespace(db_manager=db, get_guild=lambda gid: guild, get_channel=lambda cid: channel,
                          get_user=lambda uid: user, fetch_user=AsyncMock(return_value=user), loop=None)
    cog = Giveaway.__new__(Giveaway)
    cog.bot, cog.card_workers, cog._swept, cog._banners = bot, {}, True, {}
    return cog, channel, user


def _row(**kw):
    base = dict(giveaway_id=7, guild_id=1, channel_id=2, message_id=3, host_id=100, prize="Nitro", winner_count=2,
                status="concluding", giveaway_type="standard", winners="[]", color=1, claim_info="Ask host",
                ends_at=datetime.now(timezone.utc), decision_duration_seconds=60, split_steal_data="{}")
    base.update(kw)
    return base


class TestCogFlows(unittest.IsolatedAsyncioTestCase):
    def db(self, entries):
        db = MagicMock()
        db.get_giveaway_entries = AsyncMock(return_value=[{"user_id": u, "ticket_count": t} for u, t in entries])
        db.get_giveaway_entry_count = AsyncMock(return_value=len(entries))
        db.record_giveaway_draw = AsyncMock()
        db.revert_giveaway_concluding = AsyncMock()
        return db

    async def test_standard_draw_skips_leavers(self):
        db = self.db([(1, 1), (2, 1), (3, 1)])
        db.mark_giveaway_concluding = AsyncMock(return_value=_row(status="active"))
        db.end_giveaway = AsyncMock(side_effect=lambda gid, w, expected: _row(status="ended", winners=str(w)))
        cog, channel, user = _cog_with(db, members={1, 3})
        ok, winners = await cog.conclude_giveaway(7)
        self.assertTrue(ok)
        self.assertEqual(sorted(winners), [1, 3])
        self.assertEqual(user.send.await_count, 2)  # claim DMs
        db.revert_giveaway_concluding.assert_not_awaited()

    async def test_split_steal_with_one_member_ends_plainly(self):
        db = self.db([(1, 1), (2, 1)])
        db.mark_giveaway_concluding = AsyncMock(return_value=_row(giveaway_type="split_or_steal"))
        db.end_giveaway = AsyncMock(side_effect=lambda gid, w, expected: _row(status="ended", giveaway_type="split_or_steal", winners=str(w)))
        db.set_giveaway_decision_pending = AsyncMock()
        cog, _, user = _cog_with(db, members={2})
        ok, winners = await cog.conclude_giveaway(7)
        self.assertTrue(ok)
        self.assertEqual(winners, [2])
        db.set_giveaway_decision_pending.assert_not_awaited()
        self.assertEqual(user.send.await_count, 1)  # winner gets claim info

    async def test_draw_failure_reverts(self):
        db = self.db([(1, 1)])
        db.mark_giveaway_concluding = AsyncMock(return_value=_row())
        db.end_giveaway = AsyncMock(side_effect=RuntimeError("db down"))
        cog, _, _ = _cog_with(db, members={1})
        ok, _ = await cog.conclude_giveaway(7)
        self.assertFalse(ok)
        db.revert_giveaway_concluding.assert_awaited_once_with(7)

    async def test_resolve_no_decision_means_nobody_wins(self):
        db = self.db([])
        db.mark_giveaway_resolving = AsyncMock(return_value=_row(status="resolving", giveaway_type="split_or_steal",
                                                                  winners="[1, 2]", split_steal_data='{"1": "steal"}'))
        db.end_giveaway = AsyncMock(side_effect=lambda gid, w, expected: _row(status="ended", winners=str(w)))
        cog, _, _ = _cog_with(db, members={1, 2})
        ok, winners = await cog.resolve_split_steal(7)
        self.assertTrue(ok)
        self.assertEqual(winners, [])

    async def test_reroll_keeps_claimed_and_excludes_past(self):
        db = self.db([(1, 1), (2, 1), (3, 1), (4, 1), (5, 1)])
        db.get_giveaway = AsyncMock(return_value=_row(status="ended", winner_count=2, winners="[1, 2]"))
        db.pool = SimpleNamespace(fetch=AsyncMock(return_value=[{"winners": "[3]"}]))
        db.replace_giveaway_winners = AsyncMock(side_effect=lambda gid, cur, new: _row(status="ended", winners=str(new)))
        cog, _, _ = _cog_with(db, members={1, 2, 3, 4, 5})
        ok, msg, new, final = await cog.reroll_winners(7, 1, keep_ids=[1], triggered_by=100)
        self.assertTrue(ok, msg)
        self.assertEqual(len(new), 1)
        self.assertIn(new[0], {4, 5})  # not a current winner, not a past winner (3)
        self.assertEqual(final[0], 1)

    async def test_reroll_refuses_split_or_steal(self):
        db = self.db([])
        db.get_giveaway = AsyncMock(return_value=_row(status="ended", giveaway_type="split_or_steal"))
        cog, _, _ = _cog_with(db, members=set())
        ok, msg, _, _ = await cog.reroll_winners(7, 1, [])
        self.assertFalse(ok)
        self.assertIn("Split or Steal", msg)
