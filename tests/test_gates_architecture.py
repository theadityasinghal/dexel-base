"""
tests/test_gates_architecture.py — Verification of commandGate and configGate Decoupling.
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from utils.command_gate import CommandGate, MODULE_CATALOG, COMMAND_TO_MODULE
from utils.guild_registry import GuildState, GuildRegistry


class TestGateArchitecture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        CommandGate.invalidate()

    async def test_module_catalog_integrity(self):
        """Ensure all catalogued modules have proper configurations."""
        self.assertIn("moderation", MODULE_CATALOG)
        self.assertIn("autolog", MODULE_CATALOG)
        self.assertIn("dehoist", MODULE_CATALOG)
        self.assertIn("activity", MODULE_CATALOG)
        self.assertIn("starboard", MODULE_CATALOG)
        self.assertIn("counting", MODULE_CATALOG)

        # Autolog and dehoist must be separate modules with config gates
        self.assertTrue(MODULE_CATALOG["autolog"]["has_config_gate"])
        self.assertTrue(MODULE_CATALOG["dehoist"]["has_config_gate"])
        self.assertFalse(MODULE_CATALOG["moderation"]["has_config_gate"])

        # Check command mapping
        self.assertEqual(COMMAND_TO_MODULE["autolog"], "autolog")
        self.assertEqual(COMMAND_TO_MODULE["dehoist"], "dehoist")
        self.assertEqual(COMMAND_TO_MODULE["ban"], "moderation")

    async def test_guild_state_defaults(self):
        """configGate defaults to OFF for background engines and ON for giveaways; AI has no configGate in Dexel Base."""
        state = GuildState(guild_id=123)
        # configGate must default to False for background workers to preserve computation and storage
        self.assertFalse(state.is_config_active("activity"))
        self.assertFalse(state.is_config_active("starboard"))
        self.assertFalse(state.is_config_active("autolog"))

        # AI has no configGate (its channel binding turns it on), so it always counts as active
        self.assertTrue(state.is_config_active("ai"))
        # Giveaways add no listeners, so they default to ON
        self.assertTrue(state.is_config_active("giveaways"))
        # AFK listens to every message, so it defaults to OFF
        self.assertFalse(state.is_config_active("user"))

    async def test_ai_default_enabled_no_notice(self):
        """Verify that /chat executes cleanly without any notice card because AI is enabled by default."""
        mock_bot = MagicMock()
        mock_registry = MagicMock()
        # Default AI check returns True
        mock_registry.is_config_active = AsyncMock(return_value=True)
        mock_bot.guild_registry = mock_registry

        # Unconfigured guild (defaults)
        CommandGate.set_cached_rules(
            guild_id=123,
            modules={},
            commands={},
        )

        allowed, reason, notice = await CommandGate.is_command_allowed(
            bot=mock_bot,
            guild_id=123,
            channel_id=999,
            command_name="chat",
        )

        self.assertTrue(allowed)
        self.assertIsNone(reason)
        self.assertIsNone(notice, "AI must not show a notice when enabled by default")

    async def test_truth_table_state_1_config_on_command_off(self):
        """State 1: configGate ON, commandGate OFF -> Command blocked, listener works."""
        mock_bot = MagicMock()
        mock_registry = MagicMock()
        mock_registry.is_config_active = AsyncMock(return_value=True)
        mock_bot.guild_registry = mock_registry

        # Set commandGate to Disabled for activity
        CommandGate.set_cached_rules(
            guild_id=123,
            modules={"activity": False},
            commands={},
        )

        allowed, reason, notice = await CommandGate.is_command_allowed(
            bot=mock_bot,
            guild_id=123,
            channel_id=999,
            command_name="activity leaderboard",
        )

        self.assertFalse(allowed)
        self.assertIsNotNone(reason)
        self.assertIn("disabled", reason.lower())
        self.assertIsNone(notice)

    async def test_truth_table_state_2_config_off_command_off(self):
        """State 2: configGate OFF, commandGate OFF -> Command blocked."""
        mock_bot = MagicMock()
        mock_registry = MagicMock()
        mock_registry.is_config_active = AsyncMock(return_value=False)
        mock_bot.guild_registry = mock_registry

        CommandGate.set_cached_rules(
            guild_id=123,
            modules={"activity": False},
            commands={},
        )

        allowed, reason, notice = await CommandGate.is_command_allowed(
            bot=mock_bot,
            guild_id=123,
            channel_id=999,
            command_name="activity leaderboard",
        )

        self.assertFalse(allowed)
        self.assertIsNotNone(reason)
        self.assertIsNone(notice)

    async def test_truth_table_state_3_config_on_command_on(self):
        """State 3: configGate ON, commandGate ON -> Command allowed without notice."""
        mock_bot = MagicMock()
        mock_registry = MagicMock()
        mock_registry.is_config_active = AsyncMock(return_value=True)
        mock_bot.guild_registry = mock_registry

        CommandGate.set_cached_rules(
            guild_id=123,
            modules={"activity": True},
            commands={},
        )

        allowed, reason, notice = await CommandGate.is_command_allowed(
            bot=mock_bot,
            guild_id=123,
            channel_id=999,
            command_name="activity leaderboard",
        )

        self.assertTrue(allowed)
        self.assertIsNone(reason)
        self.assertIsNone(notice)

    async def test_truth_table_state_4_config_off_command_on_operational(self):
        """
        State 4: configGate OFF, commandGate ON ->
        Command blocked with a notice (no rejection reason, no 'Engine' terminology).
        """
        mock_bot = MagicMock()
        mock_registry = MagicMock()
        mock_registry.is_config_active = AsyncMock(return_value=False)
        mock_bot.guild_registry = mock_registry

        CommandGate.set_cached_rules(
            guild_id=123,
            modules={"activity": True},
            commands={},
        )

        allowed, reason, notice = await CommandGate.is_command_allowed(
            bot=mock_bot,
            guild_id=123,
            channel_id=999,
            command_name="activity leaderboard",
        )

        self.assertFalse(allowed)
        self.assertIsNone(reason)
        self.assertIsNotNone(notice)
        self.assertIn("disabled", notice)
        self.assertIn("/dashboard", notice)
        self.assertNotIn("Engine", notice)
        self.assertNotIn("engine", notice.lower())

    async def test_truth_table_state_4_config_off_command_on_configuration_command(self):
        """
        State 4: configGate OFF, commandGate ON for config command (e.g. /activity setup) ->
        Clean execution without warning notice so admins can configure and enable.
        """
        mock_bot = MagicMock()
        mock_registry = MagicMock()
        mock_registry.is_config_active = AsyncMock(return_value=False)
        mock_bot.guild_registry = mock_registry

        CommandGate.set_cached_rules(
            guild_id=123,
            modules={"activity": True},
            commands={},
        )

        allowed, reason, notice = await CommandGate.is_command_allowed(
            bot=mock_bot,
            guild_id=123,
            channel_id=999,
            command_name="activity setup",
        )

        self.assertTrue(allowed)
        self.assertIsNone(reason)
        self.assertIsNone(notice)

    async def test_config_off_exempt_commands_still_run(self):
        """User & AFK disabled: /afk list is blocked, but /profile, /settings and /afk setup still run."""
        mock_bot = MagicMock()
        mock_bot.guild_registry.is_config_active = AsyncMock(return_value=False)
        CommandGate.set_cached_rules(123, {}, {})

        allowed, _, notice = await CommandGate.is_command_allowed(mock_bot, 123, 999, "afk list")
        self.assertFalse(allowed)
        self.assertIsNotNone(notice)
        for name in ("profile", "settings", "afk setup"):
            allowed, reason, notice = await CommandGate.is_command_allowed(mock_bot, 123, 999, name)
            self.assertTrue(allowed, name)
            self.assertIsNone(notice, name)

    async def test_channel_restriction(self):
        """Check channel allowlist restrictions."""
        mock_bot = MagicMock()
        mock_registry = MagicMock()
        mock_registry.is_config_active = AsyncMock(return_value=True)
        mock_bot.guild_registry = mock_registry

        CommandGate.set_cached_rules(
            guild_id=123,
            modules={
                "starboard": {
                    "enabled": True,
                    "allowed_channels": ["111", "222"],
                    "disallowed_channels": [],
                }
            },
            commands={},
        )

        # In disallowed channel 333
        allowed, reason, _ = await CommandGate.is_command_allowed(
            bot=mock_bot,
            guild_id=123,
            channel_id=333,
            command_name="starboard leaderboard",
        )
        self.assertFalse(allowed)
        self.assertIn("restricted to specific channels", reason)

        # In allowed channel 111
        allowed, reason, _ = await CommandGate.is_command_allowed(
            bot=mock_bot,
            guild_id=123,
            channel_id=111,
            command_name="starboard leaderboard",
        )
        self.assertTrue(allowed)
        self.assertIsNone(reason)

    async def test_disabled_parent_cannot_be_reenabled(self):
        """A more specific enabled rule never overrides a disabled parent command."""
        mock_bot = MagicMock()
        mock_bot.guild_registry.is_config_active = AsyncMock(return_value=True)
        CommandGate.set_cached_rules(123, {}, {"ticket": {"enabled": False}, "ticket close": {"enabled": True}})

        allowed, reason, _ = await CommandGate.is_command_allowed(mock_bot, 123, 999, "ticket close")
        self.assertFalse(allowed)
        self.assertIn("/ticket", reason)

    async def test_subcommand_names_do_not_collide_with_other_rules(self):
        """A rule on a top-level command must not match same-named subcommands elsewhere."""
        mock_bot = MagicMock()
        mock_bot.guild_registry.is_config_active = AsyncMock(return_value=True)
        CommandGate.set_cached_rules(123, {}, {"leaderboard": False, "chat": False})

        for name in ("activity leaderboard", "starboard leaderboard", "ai chat"):
            allowed, _, _ = await CommandGate.is_command_allowed(mock_bot, 123, 999, name)
            self.assertTrue(allowed, name)

        allowed, _, _ = await CommandGate.is_command_allowed(mock_bot, 123, 999, "chat")
        self.assertFalse(allowed)

    async def test_channel_rules_intersect_across_levels(self):
        """Allowlists at module and command level must both pass."""
        mock_bot = MagicMock()
        mock_bot.guild_registry.is_config_active = AsyncMock(return_value=True)
        CommandGate.set_cached_rules(
            123,
            {"starboard": {"enabled": True, "allowed_channels": ["111", "222"]}},
            {"starboard leaderboard": {"enabled": True, "allowed_channels": ["222"]}},
        )
        allowed, _, _ = await CommandGate.is_command_allowed(mock_bot, 123, 111, "starboard leaderboard")
        self.assertFalse(allowed)
        allowed, _, _ = await CommandGate.is_command_allowed(mock_bot, 123, 222, "starboard leaderboard")
        self.assertTrue(allowed)

    async def test_category_allowlist(self):
        """Allowlisting a category admits every channel inside it."""
        mock_bot = MagicMock()
        mock_bot.guild_registry.is_config_active = AsyncMock(return_value=True)
        CommandGate.set_cached_rules(123, {"starboard": {"enabled": True, "allowed_channels": ["555"]}}, {})
        allowed, _, _ = await CommandGate.is_command_allowed(
            mock_bot, 123, 999, "starboard leaderboard", category_id=555
        )
        self.assertTrue(allowed)

    async def test_command_gate_keeps_last_rules_on_db_error(self):
        """A DB failure must not lift restrictions that were already loaded (no fail-open)."""
        mock_bot = MagicMock()
        mock_bot.db_manager.get_guild_command_rules = AsyncMock(side_effect=RuntimeError("db down"))
        CommandGate._cache[123] = ({"moderation": False}, {}, 0.0)  # expired entry

        modules, _ = await CommandGate.get_guild_rules(mock_bot, 123)
        self.assertEqual(modules, {"moderation": False})
        allowed, _, _ = await CommandGate.is_command_allowed(mock_bot, 123, 999, "ban")
        self.assertFalse(allowed)

    async def test_registry_keeps_last_state_on_db_error(self):
        """A DB failure must not flip every background feature off."""
        bot = MagicMock()
        bot.db_manager.get_guild_config_gate_status = AsyncMock(side_effect=RuntimeError("db down"))
        registry = GuildRegistry(bot, ttl=300.0)
        registry._cache[123] = GuildState(guild_id=123, config_gate={"starboard": True}, cached_at=-1000.0)

        self.assertTrue(await registry.is_config_active(123, "starboard"))

    async def test_config_gate_status_uses_only_gate_table_and_catalog_defaults(self):
        """Missing keys resolve to catalog defaults; no legacy tables are consulted."""
        from utils.command_gate import CONFIG_GATE_DEFAULTS
        from utils.db.mixins.command_rules import CommandRulesMixin

        db = CommandRulesMixin()
        db.pool = MagicMock()
        db.pool.fetchval = AsyncMock(return_value='{"starboard": true}')
        db.pool.fetchrow = AsyncMock(side_effect=AssertionError("legacy fallback must not run"))

        status = await db.get_guild_config_gate_status(123)
        self.assertEqual(set(status), set(CONFIG_GATE_DEFAULTS))
        self.assertTrue(status["starboard"])
        self.assertFalse(status["activity"])
        self.assertNotIn("ai", status)
        self.assertTrue(status["giveaways"])

    async def test_update_config_gate_rejects_unknown_keys(self):
        from utils.db.mixins.command_rules import CommandRulesMixin

        db = CommandRulesMixin()
        db.pool = MagicMock()
        db.pool.execute = AsyncMock()
        with self.assertRaises(ValueError):
            await db.update_guild_config_gate(123, moderation=True)
        with self.assertRaises(ValueError):
            await db.update_guild_config_gate(123, games=True)
        db.pool.execute.assert_not_called()

    async def test_set_config_gate_invalidates_caches(self):
        from utils import gates

        bot = MagicMock()
        bot.db_manager.update_guild_config_gate = AsyncMock(return_value={"feeds": True})
        await gates.set_config_gate(bot, 123, feeds=True)
        bot.db_manager.update_guild_config_gate.assert_awaited_once_with(123, feeds=True)
        bot.guild_registry.invalidate.assert_called_with(123)

    async def test_view_module_mapping(self):
        """Posted panels are gated by the module that defines them; the /server hub never is."""
        from utils.command_gate import module_for_class

        def cls_in(mod):
            return type("V", (), {"__module__": mod})

        self.assertEqual(module_for_class(cls_in("cogs.giveaways.giveaway")), "giveaways")
        self.assertEqual(module_for_class(cls_in("cogs.tickets.tickets")), "tickets")
        self.assertEqual(module_for_class(cls_in("cogs.server.activity")), "activity")
        self.assertEqual(module_for_class(cls_in("cogs.user.afk_ui")), "user")
        self.assertIsNone(module_for_class(cls_in("cogs.server.server")))
        self.assertIsNone(module_for_class(cls_in("cogs.meta.help")))

    async def test_component_gate_blocks_disabled_module(self):
        CommandGate.set_cached_rules(123, {"giveaways": False}, {})
        interaction = SimpleNamespace(guild_id=123, channel_id=999, channel=SimpleNamespace(parent_id=None, category_id=None))
        allowed, reason = await CommandGate.check_component(MagicMock(), interaction, "giveaways")
        self.assertFalse(allowed)
        self.assertIn("Giveaways", reason)

if __name__ == "__main__":
    unittest.main()
