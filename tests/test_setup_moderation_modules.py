"""AutoLog, Dehoist and Honeypot on the setup panel toolkit: specs, 1-click stages, panels, commands."""

import unittest
from collections import Counter
from types import SimpleNamespace
from unittest import mock

import discord
from discord.ext import commands

from utils.modules import get_spec
from utils.modules.stage import CHANGE, OK, StageContext, build_plan


def perms(**on):
    p = discord.Permissions.none()
    for k, v in on.items():
        setattr(p, k, v)
    return p


POST = dict(view_channel=True, send_messages=True, embed_links=True)
TRAP_BOT = dict(view_channel=True, send_messages=True, manage_messages=True, read_message_history=True, embed_links=True)
EVERYONE = dict(view_channel=True, send_messages=True, read_message_history=True)


def text_channel(cid, name, me_perms, everyone_perms=None):
    ch = mock.MagicMock(spec=discord.TextChannel)
    ch.id, ch.name, ch.mention = cid, name, f"<#{cid}>"
    ch.permissions_for.side_effect = lambda target: (everyone_perms or perms()) if getattr(target, "id", None) == 1 else me_perms
    ch.fetch_message = mock.AsyncMock(side_effect=discord.NotFound(mock.MagicMock(status=404), "gone"))
    return ch


class Obj(SimpleNamespace):
    __hash__ = object.__hash__   # usable as an overwrites key


def guild(channels=(), guild_perms=None, members=()):
    me = Obj(id=999, guild_permissions=guild_perms or perms())
    by_id = {c.id: c for c in channels}
    return SimpleNamespace(id=1, me=me, text_channels=list(channels), get_channel=by_id.get, roles=[],
                           members=list(members), chunked=True, emojis=[], get_role=lambda rid: None,
                           default_role=Obj(id=1, is_default=lambda: True))


class FakeDB:
    def __init__(self, autolog=None):
        self.autolog = autolog or {}
        self.writes = []

    async def update_module_config(self, module, guild_id, **values):
        self.writes.append((module, values))

    async def get_module_config(self, module, guild_id):
        return get_spec(module).defaults() | {"enabled": False} | self.autolog


def ctx_for(module, g, db=None, **cfg):
    return StageContext(None, g, db or FakeDB(), get_spec(module).defaults() | {"enabled": False} | cfg, module)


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


def labels(view):
    return [getattr(c, "label", None) for c in components(view)]


def texts(view):
    return "\n".join(c.content for c in components(view) if isinstance(c, discord.ui.TextDisplay))


BOT = SimpleNamespace(get_cog=lambda n: None)


# --- specs ---------------------------------------------------------------------------------------

class TestSpecs(unittest.TestCase):

    def test_autolog_has_every_detector_once(self):
        import re

        from utils.db.schema import SCHEMA_SQL
        from utils.modules.specs.autolog import DETECTORS

        columns = set(re.findall(r"\b(log_[a-z_]+) BOOLEAN", SCHEMA_SQL.split("autolog_events_daily", 1)[0]))
        self.assertEqual(set(DETECTORS), columns)
        self.assertEqual(len(DETECTORS), len(set(DETECTORS)))
        self.assertTrue(all(get_spec("autolog").field(k).default is True for k in DETECTORS))

# --- 1-click stages ------------------------------------------------------------------------------

class TestAutoLogStage(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_server_creates_private_mod_logs(self):
        g = guild(guild_perms=perms(manage_channels=True, manage_roles=True))
        plan = await build_plan(get_spec("autolog").stage, ctx_for("autolog", g))
        self.assertIn("Create a private #mod-logs", plan.changes[0].check.text)
        self.assertEqual(plan.changes[-1].check.text, "Turn AutoLog on")
        self.assertFalse(plan.blocked)

    async def test_create_needs_manage_channels(self):
        plan = await build_plan(get_spec("autolog").stage, ctx_for("autolog", guild()))
        self.assertTrue(plan.blocked)
        self.assertEqual([p.perm for p in plan.missing], ["manage_channels"])

    async def test_reuses_mod_log_channel_and_fixes_access(self):
        ch = text_channel(5, "mod-log", perms(view_channel=True))
        g = guild([ch], perms(manage_channels=True, manage_roles=True))
        plan = await build_plan(get_spec("autolog").stage, ctx_for("autolog", g))
        self.assertEqual([l.item.key for l in plan.changes], ["channel", "access", "gate"])
        self.assertEqual(plan.changes[0].check.text, "Use <#5> as the log channel")

    async def test_detectors_and_done(self):
        ch = text_channel(5, "logs", perms(**POST))
        g = guild([ch])
        plan = await build_plan(get_spec("autolog").stage, ctx_for("autolog", g, channel_id=5, log_bans=False,
                                                                     log_voice_events=False, enabled=True))
        self.assertEqual([l.item.key for l in plan.changes], ["detectors"])   # voice is left alone
        plan = await build_plan(get_spec("autolog").stage, ctx_for("autolog", g, channel_id=5, enabled=True))
        self.assertEqual(plan.changes, [])

    async def test_preset_must_be_text(self):
        ctx = ctx_for("autolog", guild())
        ctx.state["preset_channel"] = SimpleNamespace(id=3, name="voice")
        plan = await build_plan(get_spec("autolog").stage, ctx)
        self.assertEqual(plan.errors, ["Pick a text channel or thread for the logs."])


class TestDehoistStage(unittest.IsolatedAsyncioTestCase):
    async def test_manage_nicknames_blocks(self):
        plan = await build_plan(get_spec("dehoist").stage, ctx_for("dehoist", guild()))
        self.assertTrue(plan.blocked)
        self.assertEqual([p.perm for p in plan.missing], ["manage_nicknames"])

    async def test_with_permission_only_gate(self):
        plan = await build_plan(get_spec("dehoist").stage, ctx_for("dehoist", guild(guild_perms=perms(manage_nicknames=True))))
        self.assertEqual([l.item.key for l in plan.changes], ["gate"])
        self.assertFalse(plan.blocked)


# --- panels --------------------------------------------------------------------------------------

def make_panel(cls_path, module, g, **cfg):
    mod, name = cls_path.rsplit(".", 1)
    cls = getattr(__import__(mod, fromlist=[name]), name)
    data = get_spec(module).defaults() | {"enabled": False, "guild_id": 1} | cfg
    return cls(BOT, 7, g, data)


class PanelChecks:
    def assert_pages(self, panel, pages):
        for page in pages:
            panel.page, panel._stack = page, ([] if page == "home" else ["home"])
            panel.render()
            self.assertLessEqual(len(components(panel)), 40, page)
            ls = labels(panel)
            self.assertEqual("Home" in ls, page not in ("home", "progress"), page)
            self.assertNotIn("Close", ls, page)
            dangers = [c for c in components(panel)
                       if isinstance(c, discord.ui.Button) and c.style == discord.ButtonStyle.danger]
            self.assertLessEqual(len(dangers), 1, page)
            self.assertNotIn("—", texts(panel), page)

    def assert_home(self, panel, title, extras):
        panel.page, panel._stack = "home", []
        panel.render()
        self.assertIn(f"{title} Setup", texts(panel))
        self.assertIn("How it works", texts(panel))
        for label in ("Settings", "More", "1-click setup", "Step by step", *extras):
            self.assertIn(label, labels(panel))


class TestAutoLogPanel(unittest.IsolatedAsyncioTestCase, PanelChecks):
    def panel(self, **cfg):
        return make_panel("cogs.moderation.autolog_ui.AutoLogSetupPanel", "autolog",
                          guild([text_channel(5, "logs", perms(**POST))]), **cfg)

    async def test_pages(self):
        p = self.panel(channel_id=5, enabled=True)
        self.assert_home(p, "AutoLog", ("Turn off", "Detectors"))
        self.assert_pages(p, ["home", "settings", "detectors", "det_moderation", "det_members", "det_messages",
                              "det_server", "det_voice", "more"])

    async def test_detector_pages_use_buttons(self):
        p = self.panel(channel_id=5)
        p.page, p._stack = "det_moderation", ["home", "detectors"]
        p.render()
        self.assertFalse(any(isinstance(c, discord.ui.Select) for c in components(p)))
        self.assertIn("Back", labels(p))
        self.assertEqual(labels(p).count("Turn off"), 7)
        self.assertIn("Turn all off", labels(p))

    async def test_status(self):
        self.assertIn("not set up", self.panel().status())
        self.assertIn("19 of 19 events", self.panel(channel_id=5, enabled=True).status())
        self.assertIn("is gone", self.panel(channel_id=77).status())


class TestDehoistPanel(unittest.IsolatedAsyncioTestCase, PanelChecks):
    def panel(self, **cfg):
        return make_panel("cogs.moderation.dehoist_ui.DehoistSetupPanel", "dehoist",
                          guild(guild_perms=perms(manage_nicknames=True)), **cfg)

    async def test_pages(self):
        p = self.panel(enabled=True)
        p.scan_results = {"total_members": 10, "total_hoisted": 3, "manageable_count": 2, "unmanageable_count": 1,
                          "char_distribution": Counter({"!": 2, ".": 1}), "entries": [],
                          "unmanageable_reasons": Counter({"Member has an exempt role (<@&55>).": 1})}
        p.batch = {"index": 1, "total": 2, "renamed": 1, "skipped": 0, "failed": 0, "stopped": False, "finished": False}
        self.assert_home(p, "Dehoist", ("Turn off", "Scan", "Dehoist member"))
        self.assert_pages(p, ["home", "settings", "scan", "progress", "more"])
        p.page = "scan"
        p.render()
        self.assertIn("Dehoist 2 members", labels(p))
        self.assertNotIn("<@&55>", texts(p))   # public panel never pings roles

    async def test_batch_runs_and_finishes(self):
        p = self.panel()
        p.message = SimpleNamespace(edit=mock.AsyncMock())
        p.batch = {"index": 0, "total": 2, "renamed": 0, "skipped": 1, "failed": 0, "stopped": False, "finished": False}
        p.page, p._stack = "progress", ["home", "scan"]
        user = SimpleNamespace(id=7, mention="<@7>")
        interaction = SimpleNamespace(user=user, response=SimpleNamespace(is_done=lambda: True),
                                      followup=SimpleNamespace(send=mock.AsyncMock()))
        results = iter([(True, "", "!a", "a"), (False, "no", "!b", "")])
        with mock.patch("cogs.moderation.dehoist_ui.dehoist_one", mock.AsyncMock(side_effect=lambda *a, **k: next(results))), \
                mock.patch("cogs.moderation.dehoist_ui.RENAME_DELAY", 0), \
                mock.patch.object(type(p), "_log_batch", mock.AsyncMock()):
            await p._run_batch(interaction, [("m1", "a"), ("m2", "b")])
        self.assertEqual((p.batch["renamed"], p.batch["failed"], p.batch["finished"]), (1, 1, True))
        self.assertIn("Home", labels(p))
        interaction.followup.send.assert_awaited()   # ephemeral result

    async def test_status_without_permission(self):
        p = make_panel("cogs.moderation.dehoist_ui.DehoistSetupPanel", "dehoist", guild())
        self.assertIn("can't rename", p.status())


# --- commands ------------------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main()
