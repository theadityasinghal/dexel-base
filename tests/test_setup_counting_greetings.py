"""Counting and greetings setup panels, specs and 1-click target stages."""

import unittest
from types import SimpleNamespace
from unittest import mock

import discord
from discord.ext import commands

from utils.modules import get_spec
from utils.modules.stage import CHANGE, OK, StageContext, build_plan
from tests.test_module_setup_toolkit import FakeDB, components, guild, perms, text_channel

COUNT = dict(view_channel=True, send_messages=True, add_reactions=True, read_message_history=True)
POST = dict(view_channel=True, send_messages=True, attach_files=True)


def labels(view):
    return [getattr(c, "label", None) for c in components(view)]


def texts(view):
    return "\n".join(c.content for c in components(view) if isinstance(c, discord.ui.TextDisplay))


def ctx(module, g, **cfg):
    base = get_spec(module).defaults() | {"enabled": False}
    return StageContext(bot=None, guild=g, db=None, cfg=base | cfg, module=module)


class TestSpecs(unittest.IsolatedAsyncioTestCase):

    async def test_greetings_accessor_has_no_updated_at(self):
        db = FakeDB()
        await db.update_module_config("greetings", 1, join_text="", join_enabled=True)
        query, args = db.pool.executed[0]
        self.assertNotIn("updated_at", query)
        self.assertEqual(args, (1, "", True))

    async def test_counting_accessor_reads_only_config(self):
        db = FakeDB(row={"channel_id": 5}, gate=True)
        cfg = await db.get_module_config("counting", 1)
        self.assertEqual((cfg["channel_id"], cfg["enabled"]), (5, True))
        self.assertIn("FROM counting", db.pool.last_select)
        self.assertNotIn("current_count", db.pool.last_select)

class TestCountingStage(unittest.IsolatedAsyncioTestCase):
    stage = staticmethod(lambda: get_spec("counting").stage)

    async def test_fresh_server_creates_channel(self):
        g = guild(guild_perms=perms(manage_channels=True))
        plan = await build_plan(self.stage(), ctx("counting", g))
        self.assertEqual([l.check.text for l in plan.changes], ["Create #counting", "Turn Counting on"])
        self.assertFalse(plan.blocked)

    async def test_reuses_named_channel_and_fixes_access(self):
        ch = text_channel(5, "🔢-counting", perms(view_channel=True, send_messages=True))
        g = guild([ch], perms(manage_channels=True, manage_roles=True))
        plan = await build_plan(self.stage(), ctx("counting", g))
        self.assertEqual([l.item.key for l in plan.changes], ["channel", "access", "gate"])
        self.assertEqual(plan.changes[0].check.text, "Count in <#5>")

    async def test_already_set_up(self):
        ch = text_channel(5, "numbers", perms(**COUNT))
        plan = await build_plan(self.stage(), ctx("counting", guild([ch]), channel_id=5, enabled=True))
        self.assertEqual(plan.changes, [])

    async def test_preset_channel(self):
        ch = text_channel(6, "game", perms(**COUNT))
        c = ctx("counting", guild([ch]), channel_id=5)
        c.state["preset_channel"] = ch
        plan = await build_plan(self.stage(), c)
        self.assertEqual(plan.changes[0].check.text, "Count in <#6>")
        c = ctx("counting", guild())
        c.state["preset_channel"] = SimpleNamespace(id=3, name="voice")
        plan = await build_plan(self.stage(), c)
        self.assertEqual(plan.errors, ["Pick a text channel for counting."])


class TestGreetingsStage(unittest.IsolatedAsyncioTestCase):
    stage = staticmethod(lambda: get_spec("greetings").stage)

    async def test_fresh_server_creates_welcome(self):
        g = guild(guild_perms=perms(manage_channels=True))
        g.system_channel = None
        plan = await build_plan(self.stage(), ctx("greetings", g))
        texts_ = [l.check.text for l in plan.changes]
        self.assertTrue(texts_[0].startswith("Create #welcome"))
        self.assertEqual(texts_[1:], ["Turn welcome messages on", "Turn Greetings on"])
        self.assertFalse(plan.blocked)

    async def test_uses_system_channel(self):
        ch = text_channel(9, "general", perms(**POST))
        g = guild([ch])
        g.system_channel = ch
        plan = await build_plan(self.stage(), ctx("greetings", g))
        self.assertIn("system channel", plan.changes[0].check.text)
        self.assertEqual(plan.missing, [])

    async def test_configured_channel_missing_access_blocks(self):
        ch = text_channel(5, "hello", perms(view_channel=True))
        g = guild([ch])
        g.system_channel = None
        plan = await build_plan(self.stage(), ctx("greetings", g, join_channel_id=5, join_enabled=True))
        self.assertEqual(plan.lines[0].check.status, OK)
        self.assertEqual([l.item.key for l in plan.changes], ["access", "gate"])
        self.assertTrue(plan.blocked)

    async def test_already_set_up(self):
        ch = text_channel(5, "hello", perms(**POST))
        plan = await build_plan(self.stage(), ctx("greetings", guild([ch]), join_channel_id=5, join_enabled=True, enabled=True))
        self.assertTrue(all(l.check.status == OK for l in plan.lines))
        self.assertNotIn(CHANGE, [l.check.status for l in plan.lines])


def _bot():
    return SimpleNamespace(get_cog=lambda n: None)


class TestCountingPanel(unittest.TestCase):
    def panel(self, **cfg):
        from cogs.games.counting_ui import CountingSetupPanel

        ch = text_channel(5, "counting", perms(**COUNT))
        data = get_spec("counting").defaults() | {"enabled": False, "guild_id": 1, "current_count": 41,
                                                   "high_score": 50, "last_user_id": None} | cfg
        return CountingSetupPanel(_bot(), 7, guild([ch]), data)

    def test_game_page(self):
        p = self.panel(channel_id=5)
        p.page, p._stack = "game", ["home"]
        p.render()
        self.assertIn("The count is 41", texts(p))
        btns = {c.label: c for c in components(p) if isinstance(c, discord.ui.Button)}
        self.assertEqual(btns["Reset to 0"].style, discord.ButtonStyle.danger)
        self.assertFalse(btns["Set"].disabled)

    def test_missing_perms_status(self):
        from cogs.games.counting_ui import CountingSetupPanel

        ch = text_channel(5, "counting", perms(view_channel=True, send_messages=True))
        data = get_spec("counting").defaults() | {"enabled": True, "channel_id": 5}
        self.assertIn("can't count", CountingSetupPanel(_bot(), 7, guild([ch]), data).status())


class TestGreetingsPanel(unittest.TestCase):
    def panel(self, **cfg):
        from cogs.server.greetings_ui import GreetingsSetupPanel

        ch = text_channel(5, "welcome", perms(**POST))
        g = guild([ch])
        g.get_role = lambda rid: None
        data = get_spec("greetings").defaults() | {"enabled": False, "guild_id": 1} | cfg
        return GreetingsSetupPanel(_bot(), 7, g, data)

class TestSendGreeting(unittest.IsolatedAsyncioTestCase):
    async def test_test_card_uses_defaults_and_no_pings(self):
        from cogs.server.greetings import send_greeting

        channel = SimpleNamespace(send=mock.AsyncMock())
        member = SimpleNamespace(id=7, mention="<@7>", display_name="Sam",
                                 guild=SimpleNamespace(name="Cafe", member_count=3))
        cfg = get_spec("greetings").defaults() | {"join_card_enabled": False}
        placeholders = {"member_count_ordinal": "3rd", "member_count": "3", "username": "sam", "server": "Cafe",
                        "mention": "<@7>", "display_name": "Sam"}
        await send_greeting(channel, member, cfg, "join", placeholders, test=True)
        kwargs = channel.send.await_args.kwargs
        body = texts(kwargs["view"])
        self.assertIn("Welcome to **Cafe**, <@7>!", body)
        self.assertIn("-# Test", body)
        self.assertEqual(kwargs["allowed_mentions"].users, False)
        self.assertNotIn("file", kwargs)

        channel.send.reset_mock()
        await send_greeting(channel, member, cfg | {"leave_card_enabled": False}, "leave", placeholders)
        kwargs = channel.send.await_args.kwargs
        self.assertIn("**Sam** left **Cafe**.", texts(kwargs["view"]))
        self.assertFalse(kwargs["allowed_mentions"].everyone)
        self.assertFalse(kwargs["allowed_mentions"].roles)


class TestAdaptersAndStartup(unittest.IsolatedAsyncioTestCase):

    async def test_commands_fit_discord_limits(self):
        from cogs.games.counting import Counting
        from cogs.server.greetings import Greeting

        intents = discord.Intents.none()
        bot = commands.Bot(command_prefix="!", intents=intents)
        await bot.add_cog(Counting(bot))
        await bot.add_cog(Greeting(bot))

        def walk(cmds):
            for c in cmds:
                yield c
                yield from walk(getattr(c, "commands", []))

        names = set()
        for c in walk(bot.tree.get_commands()):
            names.add(c.qualified_name)
            self.assertLessEqual(len(c.name), 32)
            self.assertLessEqual(len(c.description), 100, c.qualified_name)
        self.assertIn("greetings", names)
        self.assertIn("counting setup", names)
        self.assertNotIn("greetings setup", names)


if __name__ == "__main__":
    unittest.main()
