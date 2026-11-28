"""Tests for utils.command_tree: global sync keeps the Activity Entry Point command."""

import asyncio
import unittest

import discord
from discord import app_commands

from utils.command_tree import CommandTree

APP_ID = 1234567890

ENTRY_POINT = {
    "id": "999",
    "application_id": str(APP_ID),
    "version": "1",
    "type": 4,
    "name": "launch",
    "description": "",
    "handler": 2,
    "integration_types": [0, 1],
    "contexts": [0, 1, 2],
}


class FakeHTTP:
    def __init__(self, existing=None, fail_fetch=False):
        self.existing = existing or []
        self.fail_fetch = fail_fetch
        self.global_payload = None
        self.guild_payload = None
        self.fetched = False

    async def get_global_commands(self, application_id):
        self.fetched = True
        if self.fail_fetch:
            raise discord.HTTPException(_FakeResponse(500), "boom")
        return list(self.existing)

    def _echo(self, payload):
        out = []
        for i, cmd in enumerate(payload):
            d = dict(cmd)
            d.setdefault("id", str(1000 + i))
            d.setdefault("application_id", str(APP_ID))
            d.setdefault("version", "1")
            d.setdefault("type", 1)
            d.setdefault("description", "")
            out.append(d)
        return out

    async def bulk_upsert_global_commands(self, application_id, payload):
        self.global_payload = payload
        return self._echo(payload)

    async def bulk_upsert_guild_commands(self, application_id, guild_id, payload):
        self.guild_payload = payload
        return self._echo(payload)


class _FakeResponse:
    def __init__(self, status):
        self.status = status
        self.reason = "error"


def make_tree(http):
    client = discord.Client(intents=discord.Intents.none())
    client._connection.application_id = APP_ID
    tree = CommandTree(client)

    @tree.command(name="ping", description="Ping")
    async def ping(interaction: discord.Interaction) -> None:  # pragma: no cover
        pass

    @tree.command(name="echo", description="Echo")
    async def echo(interaction: discord.Interaction, text: str) -> None:  # pragma: no cover
        pass

    tree._http = http
    return tree


def stock_payload(tree):
    return [c.to_dict(tree) for c in tree._get_all_commands(guild=None)]


def run(coro):
    return asyncio.run(coro)


class CommandTreeSyncTests(unittest.TestCase):
    def test_entry_point_kept(self):
        http = FakeHTTP(existing=[{"id": "1", "type": 1, "name": "old"}, ENTRY_POINT])
        tree = make_tree(http)
        synced = run(tree.sync())
        self.assertEqual(http.global_payload, stock_payload(tree) + [ENTRY_POINT])
        self.assertEqual(sorted(c.name for c in synced), ["echo", "ping"])
        self.assertTrue(all(isinstance(c, app_commands.AppCommand) for c in synced))

    def test_no_entry_point_matches_stock(self):
        http = FakeHTTP(existing=[{"id": "1", "type": 1, "name": "ping"}])
        tree = make_tree(http)
        run(tree.sync())
        self.assertEqual(http.global_payload, stock_payload(tree))

    def test_fetch_failure_falls_back_to_stock(self):
        http = FakeHTTP(fail_fetch=True)
        tree = make_tree(http)
        with self.assertLogs("dexel.command_tree", level="WARNING"):
            synced = run(tree.sync())
        self.assertEqual(http.global_payload, stock_payload(tree))
        self.assertEqual(len(synced), 2)

    def test_guild_sync_untouched(self):
        http = FakeHTTP(existing=[ENTRY_POINT])
        tree = make_tree(http)
        guild = discord.Object(id=42)
        tree.copy_global_to(guild=guild)
        run(tree.sync(guild=guild))
        self.assertFalse(http.fetched)
        self.assertIsNone(http.global_payload)
        self.assertEqual(http.guild_payload, [c.to_dict(tree) for c in tree._get_all_commands(guild=guild)])


if __name__ == "__main__":
    unittest.main()
