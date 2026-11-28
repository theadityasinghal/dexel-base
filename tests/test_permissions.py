"""
tests/test_permissions.py — resources/permissions.json loader, checker and the website copy.
"""

import hashlib
import json
import os
import unittest
from types import SimpleNamespace

import discord

from utils import permissions as P
from utils.mentions import allowed_mentions_for, can_mention_role

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEBSITE_COPY = os.path.join(os.path.dirname(ROOT), "dexelwebsite", "resources", "permissions.json")


def perms(**on):
    return SimpleNamespace(**{f: on.get(f, False) for f in discord.Permissions.VALID_FLAGS})


def member(uid=10, owner_id=1, **on):
    return SimpleNamespace(id=uid, guild=SimpleNamespace(owner_id=owner_id), guild_permissions=perms(**on))


class TestPermissionSpec(unittest.TestCase):
    def test_every_entry_resolves(self):
        for mod, spec in P.SPEC.modules.items():
            for kind in P.KINDS:
                for key in spec.get(kind) or {}:
                    P.SPEC.resolve(mod, kind, key)

    def test_unknown_perm_rejected(self):
        bad = json.loads(json.dumps(P.SPEC.data))
        bad["modules"]["giveaways"]["commands"]["giveaway list"] = {"any_of": ["manage_everything"]}
        with self.assertRaises(ValueError):
            P.PermissionsSpec(bad)

    def test_broken_same_as_rejected(self):
        bad = json.loads(json.dumps(P.SPEC.data))
        bad["modules"]["giveaways"]["commands"]["giveaway list"] = {"same_as": "commands.nope"}
        with self.assertRaises(ValueError):
            P.PermissionsSpec(bad)

    def test_giveaway_rules(self):
        self.assertTrue(P.check(member(manage_events=True), "giveaways", "commands", "giveaway create")[0])
        self.assertTrue(P.check(member(manage_guild=True), "giveaways", "commands", "giveaway create")[0])
        self.assertFalse(P.check(member(), "giveaways", "commands", "giveaway create")[0])
        # Host can manage their own giveaway without any server permission
        self.assertTrue(P.check(member(uid=5), "giveaways", "commands", "giveaway end", record_owner_id=5)[0])
        self.assertFalse(P.check(member(uid=5), "giveaways", "commands", "giveaway end", record_owner_id=6)[0])
        # API keys share the command rule
        self.assertTrue(P.check(member(uid=5), "giveaways", "api", "reroll", record_owner_id=5)[0])
        self.assertTrue(P.check(member(), "giveaways", "commands", "giveaway list")[0])

    def test_bypasses(self):
        self.assertTrue(P.check(member(administrator=True), "giveaways", "commands", "giveaway create")[0])
        self.assertTrue(P.check(member(uid=1, owner_id=1), "giveaways", "commands", "giveaway create")[0])
        # bot_owner entries ignore administrator
        self.assertFalse(P.check(member(administrator=True), "core", "commands", "embed")[0])

    def test_describe_text(self):
        self.assertEqual(P.describe_key("giveaways", "giveaway create"), "Manage Events or Manage Server")
        self.assertEqual(P.describe_key("giveaways", "giveaway end"), "Manage Events or Manage Server, or the giveaway host")
        self.assertEqual(P.describe_key("giveaways", "giveaway list"), "Everyone")

class TestMentions(unittest.TestCase):
    def role(self, mentionable=False, default=False):
        return SimpleNamespace(mentionable=mentionable, is_default=lambda: default, id=99)

    def test_role_rules(self):
        plain = member()
        boss = member(mention_everyone=True)
        self.assertFalse(can_mention_role(plain, self.role(mentionable=False)))
        self.assertTrue(can_mention_role(plain, self.role(mentionable=True)))
        self.assertTrue(can_mention_role(boss, self.role(mentionable=False)))
        self.assertFalse(can_mention_role(plain, self.role(default=True)))

    def test_allowed_mentions(self):
        am = allowed_mentions_for(member(), roles=[self.role(mentionable=False)])
        self.assertFalse(am.everyone)
        self.assertEqual(am.roles, [])
        am2 = allowed_mentions_for(member(mention_everyone=True))
        self.assertTrue(am2.everyone)


class TestMigratedRules(unittest.TestCase):

    def test_registry_hides_and_blocks_tools(self):
        import asyncio
        import utils.agent.runner  # noqa: F401
        from utils.agent.registry import registry

        ctx = SimpleNamespace(guild=SimpleNamespace(id=42, owner_id=1), author=member(uid=10), author_id=10, channel=None, bot=None)
        names = {d.name for d in registry.get_tool_definitions(ctx).function_declarations}
        self.assertNotIn("list_server_bans", names)
        self.assertIn("get_member_info", names)
        ctx.author = member(uid=10, ban_members=True)
        names = {d.name for d in registry.get_tool_definitions(ctx).function_declarations}
        self.assertIn("list_server_bans", names)
        ctx.author = member(uid=10)
        from unittest import mock
        from utils.command_gate import CommandGate

        async def no_rules(*_a, **_k):
            return {}, {}

        with mock.patch.object(CommandGate, "get_guild_rules", no_rules):
            res = asyncio.run(registry.execute("list_server_bans", ctx))
        self.assertIn("Permission Denied", res["error"])

    def test_ticket_close(self):
        from cogs.tickets.tickets import can_close_ticket

        ticket = {"user_id": 5}
        cfg = {"staff_role_id": 77}
        self.assertTrue(can_close_ticket(member(uid=5), ticket, cfg))
        self.assertFalse(can_close_ticket(member(uid=6), ticket, cfg))
        self.assertTrue(can_close_ticket(member(uid=6, manage_channels=True), ticket, cfg))
        staff = member(uid=6)
        staff.roles = [SimpleNamespace(id=77)]
        self.assertTrue(can_close_ticket(staff, ticket, cfg))
        self.assertFalse(can_close_ticket(member(uid=6), ticket, cfg, kind="components", key="close"))

    def test_music_queue_owner(self):
        from cogs.music.music_ui import _queue_owner_id

        mine = SimpleNamespace(extras={"requester_id": 5, "requester_name": "a"}, title="t", author="a", length=1, uri="", artwork=None, identifier="x")
        theirs = SimpleNamespace(extras={"requester_id": 6, "requester_name": "b"}, title="t", author="b", length=1, uri="", artwork=None, identifier="y")
        self.assertEqual(_queue_owner_id(SimpleNamespace(queue=[mine, mine]), 5), 5)
        self.assertIsNone(_queue_owner_id(SimpleNamespace(queue=[mine, theirs]), 5))
        self.assertTrue(P.check(member(uid=5), "music", "components", "queue_edit", record_owner_id=5)[0])
        self.assertFalse(P.check(member(uid=5), "music", "components", "queue_edit", record_owner_id=None)[0])

    def test_owner_only_commands(self):
        self.assertFalse(P.check(member(uid=1, owner_id=1, administrator=True), "core", "commands", "embed")[0])
        self.assertTrue(P.check(member(uid=P._owner_id()), "core", "commands", "embed")[0])


if __name__ == "__main__":
    unittest.main()
