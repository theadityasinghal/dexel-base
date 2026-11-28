"""Regression tests for the AI agent fixes (registry, runner, tools, SSRF guard, BYOK encryption)."""

import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest import mock

import discord

import utils.agent.runner as runner_mod  # loads every tool into the registry
from utils.agent.registry import ORCHESTRATOR_TOOL_NAMES, _coerce, _id_to_int, registry
from utils.ai_errors import AIErrorKind, AIUnavailableError


def ctx(guild=None, author=None, author_id=1):
    return SimpleNamespace(guild=guild, author=author or SimpleNamespace(id=author_id), author_id=author_id,
                           channel=None, channel_id=None, extra={}, db=None, bot=None,
                           staged_actions=[], attached_view=None)


class RegistryTests(unittest.TestCase):
    def test_get_tool_info_accepts_tool_name_argument(self):
        res = asyncio.run(registry.execute("get_tool_info", ctx(), tool_name="web_search"))
        self.assertNotIn("error", res)
        self.assertEqual(res["name"], "web_search")

    def test_stray_arguments_are_dropped_and_missing_ones_reported(self):
        res = asyncio.run(registry.execute("get_tool_info", ctx(), tool_name="web_search", ctx="x", bogus=1))
        self.assertNotIn("error", res)
        res = asyncio.run(registry.execute("get_tool_info", ctx()))
        self.assertIn("missing required parameter", res["error"])

    def test_snowflake_params_are_strings_in_the_schema(self):
        params = registry._tools["get_message_by_id"]["parameters"]["properties"]
        self.assertEqual(params["message_id"]["type"], "string")
        self.assertIn("message_id", registry._tools["get_message_by_id"]["id_params"])
        self.assertEqual(_id_to_int("1234567890123456789"), 1234567890123456789)
        self.assertEqual(_id_to_int("<#1234567890123456789>"), 1234567890123456789)

    def test_primitive_coercion(self):
        self.assertEqual(_coerce("5", int), 5)
        self.assertEqual(_coerce(5.0, int), 5)
        self.assertIs(_coerce("true", bool), True)
        self.assertEqual(_coerce("2.5", float), 2.5)

    def test_orchestrator_and_provider_exports(self):
        c = ctx()
        names = {d.name for d in registry.get_tool_definitions(c, is_orchestrator=True).function_declarations}
        self.assertTrue(names)
        self.assertTrue(names <= ORCHESTRATOR_TOOL_NAMES)
        openai = registry.get_openai_tools(c)
        self.assertTrue(openai and len(openai) <= 128)
        self.assertIn("input_schema", registry.get_anthropic_tools(c)[0])

    def test_permission_tools_need_the_permission_to_run(self):
        guild = SimpleNamespace(id=5, get_member=lambda _id: None)
        author = SimpleNamespace(id=9, display_name="M", guild_permissions=discord.Permissions.none())
        res = asyncio.run(registry.execute("send_webhook_message", ctx(guild=guild, author=author, author_id=9),
                                           webhook_url="https://discord.com/api/webhooks/1/x", content="hi"))
        self.assertIn("Permission Denied", res["error"])
        self.assertEqual(registry._tools["edit_bot_message"]["required_perm"], "manage_messages")


class RunnerTests(unittest.TestCase):
    def test_mutations_run_in_order(self):
        order = []

        async def one(name):
            await asyncio.sleep(0.02 if name == "create_role" else 0)
            order.append(name)
            return name

        calls = ["create_role", "create_text_channel"]
        asyncio.run(runner_mod._run_calls(calls, lambda c: c, one))
        self.assertEqual(order, calls)

    def test_reads_run_concurrently(self):
        order = []

        async def one(name):
            await asyncio.sleep(0.02 if name == "web_search" else 0)
            order.append(name)
            return name

        asyncio.run(runner_mod._run_calls(["web_search", "get_tool_info"], lambda c: c, one))
        self.assertEqual(order, ["get_tool_info", "web_search"])

    def test_empty_pool_raises_typed_error(self):
        pool = mock.MagicMock()
        pool.get_candidate_workers.return_value = []
        pool.soonest_recovering.return_value = []
        runner = runner_mod.AgentRunner(provider="google")
        with mock.patch.object(runner_mod, "llm_pool", pool):
            with self.assertRaises(AIUnavailableError) as cm:
                asyncio.run(runner._call_gemini_cascade(contents=[], system_instruction="s", tools=[]))
        self.assertEqual(cm.exception.kind, AIErrorKind.BUSY)


class NetworkTests(unittest.TestCase):
    def test_private_targets_are_blocked(self):
        from utils.network import is_safe_url

        for url in ("http://127.0.0.1/", "http://localhost:8080", "http://169.254.169.254/latest/meta-data",
                    "http://10.0.0.5/", "ftp://example.com/", "http://metadata.internal/"):
            self.assertFalse(is_safe_url(url)[0], url)

    def test_fetch_webpage_refuses_internal_addresses(self):
        res = asyncio.run(registry.execute("fetch_webpage", ctx(), url="http://127.0.0.1:5432/"))
        self.assertIn("can't be fetched", res["error"])


class CryptoTests(unittest.TestCase):
    def test_no_key_means_no_byok(self):
        from utils import crypto

        with mock.patch.dict(os.environ, {"ENCRYPTION_KEY": ""}):
            self.assertFalse(crypto.byok_enabled())
            with self.assertRaises(crypto.EncryptionKeyMissing):
                crypto.encrypt_api_key("sk-test")
            self.assertIsNone(crypto.decrypt_api_key("anything"))
        with mock.patch.dict(os.environ, {"ENCRYPTION_KEY": "a-strong-test-secret"}):
            token = crypto.encrypt_api_key("sk-test")
            self.assertEqual(crypto.decrypt_api_key(token), "sk-test")


class ToolFixTests(unittest.TestCase):
    def test_automod_triggers_build(self):
        from utils.agent.tools.automod_tools import build_automod_trigger

        self.assertEqual(build_automod_trigger("mention", mention_limit=7).mention_limit, 7)
        presets = build_automod_trigger("preset", presets=["slurs"]).presets
        self.assertTrue(presets.slurs)
        self.assertFalse(presets.profanity)

    def test_callers_cannot_read_hidden_channels(self):
        from utils.agent.tools.discord_tools import caller_cannot_read

        author = mock.MagicMock(spec=discord.Member)
        author.id = 42
        hidden = SimpleNamespace(permissions_for=lambda m: discord.Permissions.none())
        visible = SimpleNamespace(permissions_for=lambda m: discord.Permissions(view_channel=True, read_message_history=True))
        c = ctx(guild=SimpleNamespace(id=1), author=author, author_id=42)
        self.assertIsNotNone(caller_cannot_read(c, hidden))
        self.assertIsNone(caller_cannot_read(c, visible))


if __name__ == "__main__":
    unittest.main()
