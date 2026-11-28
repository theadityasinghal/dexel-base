"""Startup safety: every cog loads, commands fit Discord's limits, help pages render, permission keys exist.

A bad command definition makes command sync fail at startup (and the bot exits), so these run without Discord.
"""

import asyncio
import json
import os
import re
import unittest

import discord
from discord import app_commands

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def cog_modules():
    for dirpath, dirnames, filenames in os.walk(os.path.join(ROOT, "cogs")):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for f in sorted(filenames):
            if f.endswith(".py") and not f.startswith("__"):
                rel = os.path.relpath(os.path.join(dirpath, f), ROOT)
                yield rel[:-3].replace(os.sep, ".")


async def loaded_bot():
    import bot as botmod

    b = botmod.Dexel()
    await b._async_setup_hook()
    errors = []
    for module in cog_modules():
        try:
            await b.load_extension(module)
        except Exception as e:  # noqa: BLE001 - reported below
            errors.append(f"{module}: {type(e).__name__}: {e}")
    return b, errors


class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot, self.errors = await loaded_bot()

    async def asyncTearDown(self):
        await self.bot.close()

    async def test_every_cog_loads(self):
        self.assertEqual(self.errors, [])

    async def test_command_limits(self):
        problems = []

        def walk(cmd):
            if len(cmd.name) > 32:
                problems.append(f"name > 32: {cmd.qualified_name}")
            desc = getattr(cmd, "description", "") or ""
            if isinstance(cmd, (app_commands.Command, app_commands.Group)) and not (1 <= len(desc) <= 100):
                problems.append(f"description {len(desc)}: {cmd.qualified_name}")
            if isinstance(cmd, app_commands.Command):
                if len(cmd.parameters) > 25:
                    problems.append(f"> 25 options: {cmd.qualified_name}")
                for p in cmd.parameters:
                    if len(p.name) > 32 or not (1 <= len(p.description or "") <= 100):
                        problems.append(f"option {cmd.qualified_name}.{p.name}")
                    for choice in p.choices or []:
                        if len(choice.name) > 100:
                            problems.append(f"choice {cmd.qualified_name}.{p.name}")
            if isinstance(cmd, app_commands.Group):
                if len(cmd.commands) > 25:
                    problems.append(f"> 25 subcommands: {cmd.qualified_name}")
                for sub in cmd.commands:
                    walk(sub)

        top = self.bot.tree.get_commands()
        for cmd in top:
            walk(cmd)
        self.assertLessEqual(len(top), 100)
        self.assertEqual(problems, [])

    async def test_help_pages_render(self):
        from cogs.meta.help import HelpView, build_command_view, leaf_commands, module_order

        view = HelpView(self.bot, 1)
        for key in [None] + module_order(view.groups):
            view.module, view.page = key, 0
            view.build()
            texts = [i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)]
            self.assertTrue(all(len(t) <= 4000 for t in texts), key)
            rows = [i for i in view.walk_children() if isinstance(i, discord.ui.ActionRow)]
            self.assertTrue(all(len(r.children) > 0 for r in rows), f"empty action row on {key}")
        for cmd in leaf_commands(self.bot):
            texts = [i.content for i in build_command_view(cmd).walk_children() if isinstance(i, discord.ui.TextDisplay)]
            self.assertTrue(all(len(t) <= 4000 for t in texts), cmd.qualified_name)

    async def test_every_command_has_a_catalog_module_or_is_core(self):
        from utils.command_gate import COMMAND_TO_MODULE, CORE_COMMANDS

        # The gate keys on the first word, lower-cased (context menus like "Summarize with AI" -> "summarize").
        roots = {c.name for t in (None, discord.AppCommandType.message, discord.AppCommandType.user)
                 for c in (self.bot.tree.get_commands() if t is None else self.bot.tree.get_commands(type=t))}
        loose = sorted(r for r in roots
                       if r.lower().split()[0] not in COMMAND_TO_MODULE and r.lower().split()[0] not in CORE_COMMANDS)
        self.assertEqual(loose, [], "add these roots to MODULE_CATALOG or CORE_COMMANDS")


class StaticTests(unittest.TestCase):
    def test_every_cog_file_has_setup(self):
        missing = []
        for module in cog_modules():
            src = open(os.path.join(ROOT, *module.split(".")) + ".py").read()
            if "async def setup(" not in src:
                missing.append(module)
        self.assertEqual(missing, [])

    def test_group_cogs_pass_short_descriptions(self):
        bad = []
        for module in cog_modules():
            src = open(os.path.join(ROOT, *module.split(".")) + ".py").read()
            for m in re.finditer(r"class \w+\(commands\.GroupCog[^)]*\)", src):
                if "description=" not in m.group(0):
                    bad.append(f"{module}: {m.group(0)}")
        self.assertEqual(bad, [])

    def test_permission_keys_used_in_code_exist(self):
        spec = json.load(open(os.path.join(ROOT, "resources", "permissions.json")))["modules"]
        missing = []
        pattern = re.compile(
            r"(?:require_perm\(\s*\"(\w+)\",\s*\"([^\"]+)\"\))|"
            r"(?:perm_check\([^,]+,\s*\"(\w+)\",\s*\"(commands|components)\",\s*\"([^\"]+)\")")
        for base in ("cogs", "utils"):
            for dirpath, _, filenames in os.walk(os.path.join(ROOT, base)):
                for f in filenames:
                    if not f.endswith(".py"):
                        continue
                    src = open(os.path.join(dirpath, f)).read()
                    for m in pattern.finditer(src):
                        if m.group(1):
                            module, kind, key = m.group(1), "commands", m.group(2)
                        else:
                            module, kind, key = m.group(3), m.group(4), m.group(5)
                        if key not in spec.get(module, {}).get(kind, {}):
                            missing.append(f"{f}: {module}.{kind}.{key}")
        self.assertEqual(sorted(set(missing)), [])


if __name__ == "__main__":
    unittest.main()
