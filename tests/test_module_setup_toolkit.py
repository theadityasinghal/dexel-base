"""Setup panel toolkit: spec fields, generic config accessor, 1-click target stage, starboard panel."""

import json
import unittest
from types import SimpleNamespace
from unittest import mock

import discord

from utils.db.mixins.module_config import ModuleConfigMixin
from utils.modules import FieldError, all_specs, get_spec
from utils.modules.spec import Field
from utils.modules.stage import CHANGE, OK, StageContext, build_plan


def perms(**on):
    p = discord.Permissions.none()
    for k, v in on.items():
        setattr(p, k, v)
    return p


POST = dict(view_channel=True, send_messages=True, embed_links=True)


def text_channel(cid, name, channel_perms):
    ch = mock.MagicMock(spec=discord.TextChannel)
    ch.id, ch.name, ch.mention = cid, name, f"<#{cid}>"
    ch.permissions_for.return_value = channel_perms
    return ch


def guild(channels=(), guild_perms=None):
    me = SimpleNamespace(id=999, guild_permissions=guild_perms or perms())
    by_id = {c.id: c for c in channels}
    return SimpleNamespace(id=1, me=me, text_channels=list(channels), get_channel=by_id.get,
                           emojis=[], default_role=SimpleNamespace(id=1))


class FakePool:
    def __init__(self, row=None):
        self.row = row
        self.executed = []

    async def fetchrow(self, query, *args):
        self.last_select = query
        return self.row

    async def execute(self, query, *args):
        self.executed.append((query, args))


class FakeDB(ModuleConfigMixin):
    def __init__(self, row=None, gate=False):
        self.pool = FakePool(row)
        self.gate = gate

    async def get_config_gate(self, guild_id, module):
        return self.gate


class TestFields(unittest.TestCase):
    def test_int_bounds(self):
        f = Field("threshold", "int", "Stars needed", default=3, min=1, max=25)
        self.assertEqual(f.validate("4"), 4)
        with self.assertRaises(FieldError):
            f.validate("30")
        with self.assertRaises(FieldError):
            f.validate("abc")

    def test_id_list_roundtrip(self):
        f = Field("ignore_channels", "channels", "Ignored", default=[], max=2)
        self.assertEqual(f.from_db('["1", 2, "x"]'), [1, 2])
        self.assertEqual(json.loads(f.to_db(["5"])), [5])
        with self.assertRaises(FieldError):
            f.validate([1, 2, 3])

    def test_reset_keeps_channel(self):
        spec = get_spec("starboard")
        self.assertNotIn("channel_id", spec.reset_values())
        self.assertEqual(spec.reset_values()["threshold"], 3)


class TestGenericAccessor(unittest.IsolatedAsyncioTestCase):
    async def test_defaults_and_gate(self):
        db = FakeDB(row=None, gate=True)
        cfg = await db.get_module_config("starboard", 1)
        self.assertEqual(cfg["threshold"], 3)
        self.assertTrue(cfg["enabled"])
        self.assertIn("FROM starboard_config", db.pool.last_select)

    async def test_row_values(self):
        db = FakeDB(row={"channel_id": 5, "star_emoji": "🔥", "threshold": 7, "ignore_channels": "[3]",
                         "allow_self_star": False, "allow_bots": True})
        cfg = await db.get_module_config("starboard", 1)
        self.assertEqual((cfg["channel_id"], cfg["threshold"], cfg["ignore_channels"]), (5, 7, [3]))

    async def test_update_upserts(self):
        db = FakeDB()
        await db.update_module_config("starboard", 1, threshold=4, ignore_channels=[9])
        query, args = db.pool.executed[0]
        self.assertIn("ON CONFLICT (guild_id) DO UPDATE", query)
        self.assertEqual(args, (1, 4, "[9]"))

    async def test_update_rejects_gate_unknown_and_bad_values(self):
        db = FakeDB()
        with self.assertRaises(ValueError):
            await db.update_module_config("starboard", 1, enabled=True)
        with self.assertRaises(ValueError):
            await db.update_module_config("starboard", 1, nope=1)
        with self.assertRaises(FieldError):
            await db.update_module_config("starboard", 1, threshold=0)
        self.assertEqual(db.pool.executed, [])


class TestStarboardStage(unittest.IsolatedAsyncioTestCase):
    def ctx(self, g, **cfg):
        base = get_spec("starboard").defaults() | {"enabled": False}
        return StageContext(bot=None, guild=g, db=None, cfg=base | cfg, module="starboard")

    async def test_fresh_server_creates_channel(self):
        g = guild(guild_perms=perms(manage_channels=True, manage_roles=True))
        plan = await build_plan(get_spec("starboard").stage, self.ctx(g))
        texts = [l.check.text for l in plan.changes]
        self.assertTrue(texts[0].startswith("Create #starboard"))
        self.assertIn("Turn Starboard on", texts)
        self.assertFalse(plan.blocked)

    async def test_missing_manage_channels_blocks(self):
        plan = await build_plan(get_spec("starboard").stage, self.ctx(guild()))
        self.assertTrue(plan.blocked)
        self.assertEqual([p.perm for p in plan.missing], ["manage_channels"])  # creating needs no overwrite fix

    async def test_reuses_named_channel(self):
        ch = text_channel(5, "⭐-starboard", perms(**POST))
        plan = await build_plan(get_spec("starboard").stage, self.ctx(guild([ch])))
        self.assertEqual(plan.changes[0].check.text, "Use <#5> as the starboard channel")
        self.assertEqual(plan.missing, [])

    async def test_already_set_up(self):
        ch = text_channel(5, "stars", perms(**POST))
        plan = await build_plan(get_spec("starboard").stage, self.ctx(guild([ch]), channel_id=5, enabled=True))
        self.assertEqual(plan.changes, [])
        self.assertTrue(all(l.check.status == OK for l in plan.lines))

    async def test_channel_without_access(self):
        ch = text_channel(5, "stars", perms(view_channel=True))
        plan = await build_plan(get_spec("starboard").stage, self.ctx(guild([ch], perms(manage_channels=True, manage_roles=True)), channel_id=5))
        self.assertEqual([l.item.key for l in plan.changes], ["access", "gate"])
        self.assertTrue(all(l.check.status == CHANGE for l in plan.changes))


def components(view):
    out = []

    def walk(items):
        for it in items:
            out.append(it)
            walk(getattr(it, "children", []) or [])
            acc = getattr(it, "accessory", None)
            if acc is not None:
                out.append(acc)

    walk(view.children)
    return out


class TestStarboardPanel(unittest.IsolatedAsyncioTestCase):
    def panel(self, **cfg):
        from cogs.starboard.starboard_ui import StarboardSetupPanel

        ch = text_channel(5, "stars", perms(**POST))
        data = get_spec("starboard").defaults() | {"enabled": False, "guild_id": 1} | cfg
        return StarboardSetupPanel(SimpleNamespace(get_cog=lambda n: None), 7, guild([ch]), data)

    async def test_home_layout(self):
        p = self.panel()
        labels = [getattr(c, "label", None) for c in components(p)]
        for label in ("Settings", "Turn on", "More", "1-click setup", "Step by step"):
            self.assertIn(label, labels)
        self.assertNotIn("Home", labels)
        text = "\n".join(c.content for c in components(p) if isinstance(c, discord.ui.TextDisplay))
        self.assertIn("Starboard Setup", text)
        self.assertIn("How it works", text)
        turn_on = next(c for c in components(p) if getattr(c, "label", None) == "Turn on")
        self.assertEqual(turn_on.style, discord.ButtonStyle.success)
        self.assertFalse(any(isinstance(c, discord.ui.Button) and c.label is None and str(c.emoji) == "✖️"
                             for c in components(p)), "no Close button")
        one_click = next(c for c in components(p) if getattr(c, "label", None) == "1-click setup")
        self.assertEqual(one_click.style, discord.ButtonStyle.primary)

    async def test_settings_page_and_colours(self):
        p = self.panel(channel_id=5, enabled=True)
        p.page, p._stack = "settings", ["home"]
        p.render()
        btns = {c.label: c for c in components(p) if isinstance(c, discord.ui.Button)}
        self.assertEqual(btns["Home"].style, discord.ButtonStyle.primary)
        self.assertIn("Edit", btns)
        p.page, p._stack = "home", []
        p.render()
        off = next(c for c in components(p) if getattr(c, "label", None) == "Turn off")
        self.assertEqual(off.style, discord.ButtonStyle.danger)

    async def test_more_page_has_home_and_reset(self):
        p = self.panel(channel_id=5, enabled=True)
        p.page = "more"
        p._stack = ["home"]
        p.render()
        labels = [getattr(c, "label", None) for c in components(p)]
        self.assertIn("Home", labels)
        self.assertIn("Reset settings", labels)
        self.assertNotIn("Back", labels)

    async def test_status_lines(self):
        self.assertIn("not set up", self.panel().status())
        self.assertIn("is on", self.panel(channel_id=5, enabled=True).status())


class TestPreviewCard(unittest.IsolatedAsyncioTestCase):
    async def test_apply_disabled_when_blocked(self):
        from utils.modules.panel import OneClickPreviewView

        g = guild()
        plan = await build_plan(get_spec("starboard").stage,
                                StageContext(None, g, None, get_spec("starboard").defaults() | {"enabled": False}, "starboard"))
        fake_panel = SimpleNamespace(module="starboard", title="Starboard", author_id=7)
        view = OneClickPreviewView(fake_panel, plan)
        apply_btn = next(c for c in components(view) if getattr(c, "label", None) == "Apply")
        self.assertTrue(apply_btn.disabled)
        text = "\n".join(c.content for c in components(view) if isinstance(c, discord.ui.TextDisplay))
        self.assertIn("Missing permissions", text)
        self.assertIn("Manage Channels in the server", text)


if __name__ == "__main__":
    unittest.main()


# --- AI ---------------------------------------------------------------------------------------

def count_components(view):
    return len(components(view))


