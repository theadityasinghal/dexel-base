"""Activity and giveaways setup panels on the toolkit: specs, 1-click stage, page layouts, API shape."""

import unittest
from types import SimpleNamespace
from unittest import mock

import discord

from tests.test_module_setup_toolkit import FakeDB, components, perms, text_channel
from utils.activity_cache import activity_cache
from utils.modules import get_spec
from utils.modules.stage import CHANGE, OK, StageContext, build_plan

GUILD_ID = 1


class FakeRole:
    def __init__(self, rid, name, position):
        self.id, self.name, self.position = rid, name, position
        self.mention = f"<@&{rid}>"
        self.color = discord.Color.default()

    def __ge__(self, other):
        return self.position >= other.position


def guild(channels=(), roles=(), guild_perms=None, top=10):
    me = SimpleNamespace(id=999, guild_permissions=guild_perms or perms(), top_role=FakeRole(900, "Dexel", top))
    chans = {c.id: c for c in channels}
    role_map = {r.id: r for r in roles}
    return SimpleNamespace(id=GUILD_ID, me=me, text_channels=list(channels), get_channel=chans.get,
                           get_role=role_map.get, get_member=lambda _id: None, emojis=[], name="Test",
                           default_role=SimpleNamespace(id=GUILD_ID))


def texts(view) -> str:
    return "\n".join(c.content for c in components(view) if isinstance(c, discord.ui.TextDisplay))


def labels(view):
    return [getattr(c, "label", None) for c in components(view)]


class ActivityState(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = (dict(activity_cache.role_tiers), dict(activity_cache.blacklists), dict(activity_cache.multipliers))
        activity_cache.role_tiers.pop(GUILD_ID, None)
        activity_cache.blacklists.pop(GUILD_ID, None)
        activity_cache.multipliers.pop(GUILD_ID, None)

    def tearDown(self):
        for store, saved in zip((activity_cache.role_tiers, activity_cache.blacklists, activity_cache.multipliers), self._saved):
            store.clear()
            store.update(saved)
        activity_cache.guild_settings.pop(GUILD_ID, None)


# --- specs -------------------------------------------------------------------------------------

class TestSpecs(unittest.IsolatedAsyncioTestCase):
    def test_activity_spec_matches_table(self):
        spec = get_spec("activity")
        self.assertEqual(spec.table, "guild_activity_settings")
        self.assertFalse(spec.has_updated_at)
        self.assertEqual(spec.cog_names, ("activity",))
        self.assertEqual(set(spec.defaults()), {
            "activity_window_days", "remove_old_roles", "notify_dm", "notify_dedicated_channel",
            "notify_current_channel", "dedicated_channel_id", "role_gain_message"})
        self.assertEqual(spec.stage.items[-1].key, "gate")

    async def test_activity_update_has_no_updated_at(self):
        db = FakeDB()
        await db.update_module_config("activity", 1, activity_window_days=14)
        query, args = db.pool.executed[0]
        self.assertNotIn("updated_at", query)
        self.assertEqual(args, (1, 14))
        from utils.modules import FieldError
        with self.assertRaises(FieldError):
            await db.update_module_config("activity", 1, activity_window_days=60)

    async def test_giveaways_has_no_table(self):
        spec = get_spec("giveaways")
        self.assertIsNone(spec.table)
        db = FakeDB(gate=True)
        self.assertEqual(await db.get_module_config("giveaways", 5), {"guild_id": 5, "enabled": True})
        await db.reset_module_config("giveaways", 5)  # no fields: a no-op, never a query
        self.assertEqual(db.pool.executed, [])


# --- activity 1-click stage --------------------------------------------------------------------

class TestActivityStage(ActivityState):
    def ctx(self, g, **cfg):
        base = get_spec("activity").defaults() | {"enabled": False}
        return StageContext(None, g, None, base | cfg, "activity")

    async def test_fresh_server_only_turns_on(self):
        plan = await build_plan(get_spec("activity").stage, self.ctx(guild()))
        self.assertEqual([l.item.key for l in plan.changes], ["gate"])
        self.assertIn("Level-ups go to DMs", [l.check.text for l in plan.correct])
        self.assertFalse(plan.blocked)

    async def test_out_of_range_window_is_fixed(self):
        plan = await build_plan(get_spec("activity").stage, self.ctx(guild(), activity_window_days=90))
        self.assertEqual(plan.changes[0].check.text, "Set the rolling window to 7 days")

    async def test_preset_channel_without_access_blocks(self):
        ch = text_channel(5, "level-ups", perms(view_channel=True))
        ctx = self.ctx(guild([ch]))
        ctx.state["preset_channel"] = ch
        plan = await build_plan(get_spec("activity").stage, ctx)
        self.assertEqual(plan.changes[0].check.text, "Post level-ups in <#5>")
        self.assertTrue(plan.blocked)
        self.assertEqual({p.perm for p in plan.missing}, {"send_messages", "attach_files"})

    async def test_configured_channel_without_access_is_fixed(self):
        ch = text_channel(5, "level-ups", perms(view_channel=True))
        g = guild([ch], guild_perms=perms(manage_channels=True, manage_roles=True))
        plan = await build_plan(get_spec("activity").stage,
                                self.ctx(g, dedicated_channel_id=5, notify_dedicated_channel=True))
        self.assertEqual(plan.changes[0].check.text, "Let Dexel post level-ups in <#5>")
        self.assertFalse(plan.blocked)

    async def test_deleted_channel_is_cleared(self):
        plan = await build_plan(get_spec("activity").stage,
                                self.ctx(guild(), dedicated_channel_id=77, notify_dedicated_channel=True))
        self.assertIn("no longer exists", plan.changes[0].check.text)

    async def test_tiers_need_manage_roles(self):
        role = FakeRole(50, "Active", 3)
        activity_cache.role_tiers[GUILD_ID] = {50: 100}
        plan = await build_plan(get_spec("activity").stage, self.ctx(guild(roles=[role])))
        self.assertTrue(plan.blocked)
        self.assertEqual([p.perm for p in plan.missing], ["manage_roles"])

    async def test_tier_above_dexel_is_an_error(self):
        role = FakeRole(50, "Active", 20)
        activity_cache.role_tiers[GUILD_ID] = {50: 100}
        plan = await build_plan(get_spec("activity").stage,
                                self.ctx(guild(roles=[role], guild_perms=perms(manage_roles=True))))
        self.assertTrue(plan.blocked)
        self.assertIn("Move Dexel's role above <@&50>", plan.errors[0])

    async def test_ready_server_is_already_set_up(self):
        role = FakeRole(50, "Active", 3)
        activity_cache.role_tiers[GUILD_ID] = {50: 100}
        plan = await build_plan(get_spec("activity").stage,
                                self.ctx(guild(roles=[role], guild_perms=perms(manage_roles=True)), enabled=True))
        self.assertEqual(plan.changes, [])
        self.assertTrue(all(l.check.status == OK for l in plan.lines))


# --- activity panel ----------------------------------------------------------------------------

class TestActivityPanel(ActivityState):
    PAGES = ("home", "settings", "roles", "announcements", "blacklist", "multipliers", "more")

    def panel(self, g=None, **cfg):
        from cogs.server.activity_ui import ActivitySetupPanel

        data = get_spec("activity").defaults() | {"enabled": False, "guild_id": GUILD_ID} | cfg
        return ActivitySetupPanel(SimpleNamespace(get_cog=lambda n: None), 7, g or guild(), data)

    def test_home_layout(self):
        p = self.panel()
        found = labels(p)
        for label in ("Settings", "Turn on", "Roles", "More", "1-click setup", "Step by step"):
            self.assertIn(label, found)
        for label in ("Home", "Back", "Close"):
            self.assertNotIn(label, found)
        self.assertIn("Activity Setup", texts(p))
        self.assertIn("How it works", texts(p))
        self.assertIn("Activity is off", p.status())

    def test_every_page_fits_and_has_home(self):
        role = FakeRole(50, "Active", 3)
        ch = text_channel(5, "level-ups", perms(view_channel=True, send_messages=True, attach_files=True))
        activity_cache.role_tiers[GUILD_ID] = {50: 100, 51: 300}
        activity_cache.blacklists[GUILD_ID]["channels"].add(5)
        activity_cache.blacklists[GUILD_ID]["text_roles"].add(50)
        activity_cache.multipliers[GUILD_ID]["roles"][50] = 1.5
        p = self.panel(guild([ch], [role], perms(manage_roles=True)), enabled=True,
                       dedicated_channel_id=5, notify_dedicated_channel=True)
        p.bl_role_id = 50
        for page in self.PAGES:
            p.page = page
            p._stack = [] if page == "home" else (["home", "settings"] if page in ("announcements", "blacklist", "multipliers") else ["home"])
            p.render()
            self.assertLessEqual(len(components(p)), 40, page)
            found = labels(p)
            if page != "home":
                self.assertIn("Home", found, page)
            self.assertEqual("Back" in found, len(p._stack) >= 2, page)
            self.assertNotIn("Close", found, page)
            for c in components(p):
                if isinstance(c, discord.ui.TextDisplay):
                    self.assertNotIn("⚠", c.content, page)

    def test_status_names_role_problems(self):
        activity_cache.role_tiers[GUILD_ID] = {50: 100}
        p = self.panel(guild(roles=[FakeRole(50, "Active", 3)]), enabled=True)
        self.assertIn("Manage Roles", p.status())
        p = self.panel(guild(roles=[FakeRole(50, "Active", 3)], guild_perms=perms(manage_roles=True)), enabled=True)
        self.assertIn("Activity is on", p.status())
        self.assertIn("1 reward role", p.status())

    def test_announcements_show_channel(self):
        p = self.panel(dedicated_channel_id=5, notify_dedicated_channel=True)
        p.page, p._stack = "announcements", ["home", "settings"]
        p.render()
        self.assertIn("On in <#5>", texts(p))
        self.assertTrue(any(isinstance(c, discord.ui.ChannelSelect) for c in components(p)))

    async def test_reload_syncs_activity_cache(self):
        p = self.panel()
        new_cfg = get_spec("activity").defaults() | {"guild_id": GUILD_ID, "enabled": True, "activity_window_days": 21}
        p.bot.db_manager = SimpleNamespace(get_module_config=mock.AsyncMock(return_value=new_cfg))
        await p.reload()
        self.assertEqual(activity_cache.get_settings(GUILD_ID)["activity_window_days"], 21)
        self.assertTrue(activity_cache.get_settings(GUILD_ID)["enabled"])
        self.assertNotIn("guild_id", activity_cache.get_settings(GUILD_ID))

    def test_levelup_message_format(self):
        from cogs.server.activity_ui import format_levelup_message

        member = SimpleNamespace(mention="<@1>", display_name="Ann")
        out = format_levelup_message("{user} got {role} in {server} ({points}, {{window}}d)", member,
                                     SimpleNamespace(name="Srv"), "Gold", "<@&2>", "Silver", "250", 7)
        self.assertEqual(out, "<@1> got Gold in Srv (250, 7d)")


# --- giveaways panel ---------------------------------------------------------------------------

GiveawaySetupPanelPage = 10     # GiveawaySetupPanel.PAGE_SIZE


class TestGiveawaysPanel(unittest.TestCase):
    def panel(self, running=(), enabled=True):
        from cogs.giveaways.giveaway_ui import GiveawaySetupPanel

        return GiveawaySetupPanel(SimpleNamespace(get_cog=lambda n: None), 7, guild(), {"guild_id": GUILD_ID, "enabled": enabled},
                                  list(running), {r["giveaway_id"]: 3 for r in running})

    def gaw(self, gid, status="active"):
        from datetime import datetime, timedelta, timezone

        return {"giveaway_id": gid, "status": status, "prize": f"Prize {gid}", "channel_id": 5, "message_id": 100 + gid,
                "ends_at": datetime.now(timezone.utc) + timedelta(hours=1), "giveaway_type": "standard"}

    def test_home_layout(self):
        p = self.panel([self.gaw(1), self.gaw(2, "paused")])
        found = labels(p)
        for label in ("Giveaways", "Turn off"):
            self.assertIn(label, found)
        for label in ("1-click setup", "Close", "Home", "Settings"):
            self.assertNotIn(label, found)
        self.assertIn("Giveaways Setup", texts(p))
        self.assertIn("1 running, 1 paused", p.status())

    def test_off_with_running_says_draws_wait(self):
        p = self.panel([self.gaw(1)], enabled=False)
        self.assertIn("No winners are drawn", p.status())
        self.assertEqual(next(c for c in components(p) if getattr(c, "label", None) == "Turn on").style,
                         discord.ButtonStyle.success)

    def test_running_page_links_and_fits(self):
        p = self.panel([self.gaw(i) for i in range(1, 31)])
        for page in ("giveaways", "settings"):
            p.page, p._stack = page, ["home"]
            p.render()
            self.assertLessEqual(len(components(p)), 40, page)
            self.assertIn("Home", labels(p), page)
            self.assertNotIn("Reset settings", labels(p), page)
        p.page = "giveaways"
        p.render()
        self.assertIn("https://discord.com/channels/1/5/101", texts(p))
        select = next(c for c in components(p) if isinstance(c, discord.ui.Select))
        self.assertEqual(len(select.options), GiveawaySetupPanelPage)
        self.assertNotIn("more.", texts(p))          # never "...and N more": the list pages instead

    def test_empty_running_page(self):
        p = self.panel()
        p.page, p._stack = "giveaways", ["home"]
        p.render()
        self.assertIn("Nothing is running", texts(p))


# --- adapter and API ---------------------------------------------------------------------------

class TestWiring(unittest.IsolatedAsyncioTestCase):

    def test_old_setup_service_is_gone(self):
        import utils.module_setup as ms

        self.assertFalse(hasattr(ms, "setup_activity"))

if __name__ == "__main__":
    unittest.main()
