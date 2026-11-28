"""Tickets and invites on the setup toolkit: specs, 1-click target stages, panels and the AI setup actions."""

import re
import unittest
from types import SimpleNamespace
from unittest import mock

import discord

from tests.test_module_setup_toolkit import components, perms, text_channel
from utils.modules import get_spec
from utils.modules.stage import CHANGE, OK, StageContext, build_plan
from utils.modules.specs.tickets import NO_STAFF_ROLE, POST_PERMS, THREAD_PERMS

THREAD = {p: True for p in THREAD_PERMS}
POST = {p: True for p in POST_PERMS}


def role(rid, name, position=1, default=False, managed=False):
    r = mock.MagicMock(spec=discord.Role)
    r.id, r.name, r.position, r.managed, r.mention = rid, name, position, managed, f"<@&{rid}>"
    r.is_default.return_value = default
    return r


def guild(channels=(), roles=(), guild_perms=None):
    me = SimpleNamespace(id=999, guild_permissions=guild_perms or perms(), top_role=role(998, "Dexel", 50))
    by_id = {c.id: c for c in channels}
    everyone = role(1, "@everyone", 0, default=True)
    all_roles = [everyone, *roles]
    by_role = {r.id: r for r in all_roles}
    return SimpleNamespace(id=1, me=me, text_channels=list(channels), categories=[], get_channel=by_id.get,
                           roles=all_roles, get_role=by_role.get, emojis=[], default_role=everyone)


def all_text(view):
    return "\n".join(c.content for c in components(view) if isinstance(c, discord.ui.TextDisplay))


def labels(view):
    return [getattr(c, "label", None) for c in components(view)]


# --- specs ---------------------------------------------------------------------------------------

class TestSpecs(unittest.TestCase):
    def _columns(self, table):
        from utils.db.schema import SCHEMA_SQL

        body = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\);", SCHEMA_SQL, re.S).group(1)
        cols = {line.split()[0] for line in body.splitlines() if line.strip()}
        cols |= set(re.findall(rf"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS (\w+)", SCHEMA_SQL))
        return cols

    def test_fields_match_tables(self):
        for key, table in (("tickets", "ticket_configs"), ("invites", "invite_config")):
            spec = get_spec(key)
            self.assertEqual(spec.table, table)
            cols = self._columns(table)
            self.assertLessEqual({f.key for f in spec.fields}, cols, key)
            self.assertEqual(spec.has_updated_at, "updated_at" in cols, key)

    def test_ticket_defaults_and_reset(self):
        spec = get_spec("tickets")
        self.assertFalse(spec.ready(spec.defaults()))
        self.assertTrue(spec.ready({"ticket_channel_id": 5, "staff_role_id": 6}))
        kept = set(spec.defaults()) - set(spec.reset_values())
        self.assertEqual(kept, {"ticket_channel_id", "category_id", "staff_role_id", "log_channel_id",
                                "panel_channel_id", "panel_message_id"})
        self.assertEqual(spec.reset_values()["auto_close_seconds"], 86400)

    def test_invite_defaults(self):
        self.assertEqual(get_spec("invites").defaults(), {"fake_threshold_days": 3, "dont_count_rejoins": True})


# --- tickets stage ---------------------------------------------------------------------------------

class TestTicketsStage(unittest.IsolatedAsyncioTestCase):
    def ctx(self, g, state=None, **cfg):
        base = get_spec("tickets").defaults() | {"enabled": False}
        return StageContext(None, g, None, base | cfg, "tickets", state=dict(state or {}))

    async def test_fresh_server_creates_everything(self):
        g = guild(roles=[role(10, "Member", 2), role(11, "Moderator", 5), role(12, "Support Team", 3)],
                  guild_perms=perms(manage_channels=True, manage_roles=True))
        plan = await build_plan(get_spec("tickets").stage, self.ctx(g))
        self.assertFalse(plan.blocked)
        self.assertEqual([l.item.key for l in plan.changes], ["channel", "staff", "log", "panel", "gate"])
        texts = [l.check.text for l in plan.changes]
        self.assertIn("Create a Tickets category with #support", texts[0])
        self.assertEqual(texts[1], "Use <@&11> as the staff role")  # highest matching role
        self.assertIn("private #ticket-logs", texts[2])
        self.assertEqual(texts[3], "Post the ticket panel in #support")

    async def test_no_staff_role_is_an_error_not_a_new_role(self):
        g = guild(roles=[role(10, "Member")], guild_perms=perms(manage_channels=True, manage_roles=True))
        plan = await build_plan(get_spec("tickets").stage, self.ctx(g))
        self.assertTrue(plan.blocked)
        self.assertEqual(plan.errors, [NO_STAFF_ROLE])
        self.assertEqual([l.item.key for l in plan.lines], ["channel", "access"])

    async def test_missing_manage_channels_blocks(self):
        g = guild(roles=[role(11, "Staff")])
        plan = await build_plan(get_spec("tickets").stage, self.ctx(g))
        self.assertTrue(plan.blocked)
        self.assertIn("manage_channels", [p.perm for p in plan.missing])

    async def test_presets_win(self):
        support = text_channel(5, "help-desk", perms(**THREAD))
        logs = text_channel(6, "mod-log", perms(**POST))
        staff = role(20, "Helpers")
        g = guild([support, logs], roles=[staff, role(11, "Staff")])
        state = {"preset_channel": support, "preset_staff_role": staff, "preset_log_channel": logs}
        plan = await build_plan(get_spec("tickets").stage, self.ctx(g, state))
        self.assertFalse(plan.blocked)
        texts = [l.check.text for l in plan.changes]
        self.assertEqual(texts[:4], ["Use <#5> as the ticket channel", "Use <@&20> as the staff role",
                                     "Use <#6> for ticket logs", "Post the ticket panel in <#5>"])

    async def test_preset_non_text_channel_is_an_error(self):
        g = guild(roles=[role(11, "Staff")])
        plan = await build_plan(get_spec("tickets").stage,
                                self.ctx(g, {"preset_channel": SimpleNamespace(id=3, name="voice")}))
        self.assertTrue(plan.blocked)
        self.assertIn("Pick a text channel for tickets", plan.errors[0])

    async def test_already_set_up(self):
        support = text_channel(5, "support", perms(**THREAD))
        support.fetch_message = mock.AsyncMock(return_value=object())
        logs = text_channel(6, "ticket-logs", perms(**POST))
        g = guild([support, logs], roles=[role(11, "Staff")])
        ctx = self.ctx(g, ticket_channel_id=5, staff_role_id=11, log_channel_id=6, panel_channel_id=5,
                       panel_message_id=77, enabled=True)
        plan = await build_plan(get_spec("tickets").stage, ctx)
        self.assertEqual(plan.changes, [])
        self.assertTrue(all(l.check.status == OK for l in plan.lines))

    async def test_deleted_panel_is_reposted_and_access_fixed(self):
        support = text_channel(5, "support", perms(view_channel=True, send_messages=True))
        support.fetch_message = mock.AsyncMock(side_effect=discord.NotFound(mock.MagicMock(status=404), "gone"))
        logs = text_channel(6, "ticket-logs", perms(**POST))
        g = guild([support, logs], roles=[role(11, "Staff")], guild_perms=perms(manage_channels=True, manage_roles=True))
        ctx = self.ctx(g, ticket_channel_id=5, staff_role_id=11, log_channel_id=6, panel_channel_id=5,
                       panel_message_id=77, enabled=True)
        plan = await build_plan(get_spec("tickets").stage, ctx)
        self.assertEqual([l.item.key for l in plan.changes], ["access", "panel"])
        self.assertTrue(all(l.check.status == CHANGE for l in plan.changes))


# --- invites stage ---------------------------------------------------------------------------------

class TestInvitesStage(unittest.IsolatedAsyncioTestCase):
    def ctx(self, g, **cfg):
        return StageContext(None, g, None, get_spec("invites").defaults() | {"enabled": False} | cfg, "invites")

    async def test_needs_manage_server(self):
        plan = await build_plan(get_spec("invites").stage, self.ctx(guild()))
        self.assertTrue(plan.blocked)
        self.assertEqual([p.perm for p in plan.missing], ["manage_guild"])

    async def test_with_permission_only_turns_on(self):
        plan = await build_plan(get_spec("invites").stage, self.ctx(guild(guild_perms=perms(manage_guild=True))))
        self.assertFalse(plan.blocked)
        self.assertEqual([l.item.key for l in plan.changes], ["gate"])
        on = await build_plan(get_spec("invites").stage,
                              self.ctx(guild(guild_perms=perms(manage_guild=True)), enabled=True))
        self.assertEqual(on.changes, [])


# --- reach_target_stage ------------------------------------------------------------------------------

class FakeDB:
    def __init__(self, cfg):
        self.cfg = cfg
        self.writes = []

    async def get_module_config(self, module, guild_id):
        return dict(self.cfg)

    async def update_module_config(self, module, guild_id, **values):
        self.writes.append(values)
        self.cfg.update(values)


class TestReachTargetStage(unittest.IsolatedAsyncioTestCase):
    async def test_staff_error_is_returned(self):
        from utils.module_setup import reach_target_stage

        db = FakeDB(get_spec("tickets").defaults() | {"enabled": False})
        bot = SimpleNamespace(db_manager=db, get_cog=lambda n: None)
        ok, text = await reach_target_stage(bot, guild(), "tickets")
        self.assertFalse(ok)
        self.assertEqual(text, NO_STAFF_ROLE)

    async def test_presets_reach_the_stage(self):
        from utils.module_setup import reach_target_stage

        staff = role(20, "Helpers")
        db = FakeDB(get_spec("tickets").defaults() | {"enabled": False})
        bot = SimpleNamespace(db_manager=db, get_cog=lambda n: None)
        report = {}
        await reach_target_stage(bot, guild(roles=[staff]), "tickets", presets={"staff_role": staff, "log_channel": None},
                                 report=report)
        self.assertIn("Use <@&20> as the staff role", [l.check.text for l in report["plan"].lines])


# --- panels ----------------------------------------------------------------------------------------

def bot():
    return SimpleNamespace(get_cog=lambda n: None)


class TestTicketsPanel(unittest.IsolatedAsyncioTestCase):
    def panel(self, **cfg):
        from cogs.tickets.tickets_ui import TicketsSetupPanel

        ch = text_channel(5, "support", perms(**THREAD))
        g = guild([ch], roles=[role(11, "Staff")])
        data = get_spec("tickets").defaults() | {"enabled": False, "guild_id": 1} | cfg
        faqs = [{"id": i, "question": f"Q{i}?" * 30, "answer": "A." * 400} for i in range(10)]
        return TicketsSetupPanel(bot(), 7, g, data, faqs, "1. Be kind\n" * 300)

    async def test_home(self):
        p = self.panel()
        for label in ("Settings", "Turn on", "Send panel", "Topics", "More", "1-click setup", "Step by step"):
            self.assertIn(label, labels(p))
        self.assertNotIn("Home", labels(p))
        self.assertIn("Tickets Setup", all_text(p))
        self.assertIn("not set up", p.status())
        send = next(c for c in components(p) if getattr(c, "label", None) == "Send panel")
        self.assertTrue(send.disabled)

    async def test_every_page_fits_and_has_home(self):
        p = self.panel(ticket_channel_id=5, staff_role_id=11, enabled=True)
        topics = [{"heading": f"Topic {i} " + "x" * 80, "subheading": "y" * 100} for i in range(10)]
        p.cfg["topics"] = topics
        p.topic_index = 3
        for page, stack in (("home", []), ("settings", ["home"]), ("faqs", ["home", "settings"]),
                            ("rules", ["home", "settings"]), ("more", ["home"]), ("topics", ["home"])):
            p.page, p._stack = page, list(stack)
            p.render()
            self.assertLessEqual(len(components(p)), 40, page)
            if page != "home":
                self.assertIn("Home", labels(p), page)
                home = next(c for c in components(p) if getattr(c, "label", None) == "Home")
                self.assertEqual(home.style, discord.ButtonStyle.primary)
            self.assertEqual("Back" in labels(p), page in ("rules", "faqs"), page)
            self.assertNotIn("Close", labels(p))
            for text in (c.content for c in components(p) if isinstance(c, discord.ui.TextDisplay)):
                self.assertLessEqual(len(text), 4000)
                self.assertNotIn("—", text)

    async def test_status_on_without_panel(self):
        p = self.panel(ticket_channel_id=5, staff_role_id=11, enabled=True)
        self.assertIn("panel isn't posted", p.status())
        p = self.panel(ticket_channel_id=5, staff_role_id=11, enabled=True, panel_channel_id=5, panel_message_id=9)
        self.assertIn("Tickets are on.", p.status())

    async def test_reset_turns_tickets_off(self):
        p = self.panel(ticket_channel_id=5, staff_role_id=11, enabled=True)
        db = mock.AsyncMock()
        db.get_module_config.return_value = get_spec("tickets").defaults() | {"enabled": False}
        db.get_ticket_faqs.return_value = []
        db.get_server_rules.return_value = ""
        interaction = mock.MagicMock()
        interaction.response.is_done.return_value = True
        interaction.edit_original_response = mock.AsyncMock()
        interaction.followup.send = mock.AsyncMock()
        with mock.patch("utils.modules.panel._get_db", return_value=db), \
                mock.patch("cogs.tickets.tickets_ui._get_db", return_value=db), \
                mock.patch("utils.modules.panel.confirm_in_place", mock.AsyncMock(return_value=True)), \
                mock.patch("utils.gates.set_config_gate", mock.AsyncMock()) as gate, \
                mock.patch("utils.config_cache.ConfigCacheManager.invalidate_guild"):
            await p._reset(interaction)
        db.reset_module_config.assert_awaited_once_with("tickets", 1)
        gate.assert_awaited_once()
        self.assertEqual(gate.await_args.kwargs, {"tickets": False})


class TestInvitesPanel(unittest.IsolatedAsyncioTestCase):
    def panel(self, guild_perms=None, **cfg):
        from cogs.server.invites_ui import InvitesSetupPanel

        roles = [role(30 + i, f"Tier {i}", i + 1) for i in range(25)]
        g = guild(roles=roles, guild_perms=perms(manage_guild=True) if guild_perms is None else guild_perms)
        data = get_spec("invites").defaults() | {"enabled": False, "guild_id": 1} | cfg
        tiers = [{"role_id": r.id, "threshold": (i + 1) * 5} for i, r in enumerate(roles)]
        return InvitesSetupPanel(bot(), 7, g, data, tiers)

    async def test_home(self):
        p = self.panel()
        for label in ("Settings", "Turn on", "Milestone roles", "More", "1-click setup", "Step by step"):
            self.assertIn(label, labels(p))
        self.assertIn("Invites Setup", all_text(p))
        self.assertIn("is off", p.status())
        self.assertIn("can't see invites", self.panel(guild_perms=perms()).status())

    async def test_every_page_fits_and_has_home(self):
        p = self.panel(enabled=True)
        for page, stack in (("home", []), ("settings", ["home"]), ("roles", ["home", "settings"]), ("more", ["home"])):
            p.page, p._stack = page, list(stack)
            p.render()
            self.assertLessEqual(len(components(p)), 40, page)
            self.assertEqual("Home" in labels(p), page != "home", page)
            self.assertEqual("Back" in labels(p), page == "roles", page)
        p.page = "more"
        p.render()
        self.assertIn("Milestone roles and invite counts are kept", all_text(p))

    async def test_tier_role_checks(self):
        from cogs.server.invites_ui import tier_role_problem

        g = guild(roles=[role(40, "Low", 2)])
        g.me.top_role = role(998, "Dexel", 50)
        g.me.top_role.__le__ = lambda s, o: False
        high = role(41, "High", 60)
        high.__ge__ = lambda s, o: True
        low = role(42, "Low", 2)
        low.__ge__ = lambda s, o: False
        self.assertIn("above Dexel", tier_role_problem(g, high))
        self.assertIsNone(tier_role_problem(g, low))
        self.assertIn("@everyone", tier_role_problem(g, g.default_role))
        self.assertIn("managed", tier_role_problem(g, role(43, "Bot", 1, managed=True)))


# --- AI setup actions ------------------------------------------------------------------------------

# --- startup -----------------------------------------------------------------------------------------

class TestStartup(unittest.IsolatedAsyncioTestCase):
    async def test_commands_fit_discord_limits(self):
        from discord.ext import commands

        from cogs.server.invites import Invites
        from cogs.tickets.tickets import Tickets

        b = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        with mock.patch("cogs.tickets.tickets.AgentRunner"), mock.patch("cogs.tickets.tickets.LLMHelper"):
            for cog in (Tickets(b), Invites(b)):
                await b.add_cog(cog)
                cog.cog_unload()
        seen = 0
        for cmd in b.tree.get_commands():
            for c in [cmd, *getattr(cmd, "commands", [])]:
                self.assertLessEqual(len(c.name), 32, c.name)
                self.assertLessEqual(len(c.description), 100, c.name)
                seen += 1
        self.assertGreaterEqual(seen, 5)
        names = {c.qualified_name for cmd in b.tree.get_commands() for c in getattr(cmd, "commands", [])}
        self.assertLessEqual({"ticket setup", "ticket close", "invites setup", "invites view"}, names)


if __name__ == "__main__":
    unittest.main()
