"""/help: browse commands by module, or look one up.

Everything comes from the live command tree (names, descriptions, options, subcommands), the module catalog
(utils/command_gate.py MODULE_CATALOG) and resources/permissions.json, so the help pages can't drift from the
commands that really exist.
"""

from typing import Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands

from config import config
from utils.command_gate import COMMAND_TO_MODULE, MODULE_CATALOG
from utils.rate_limiter import command_cooldown
from utils.ui import COLOR_DEFAULT, EMOJI_REPLY, EMOJI_REPLYCONT

CORE_KEY = "core"
CORE_NAME = "Bot & Server"
PAGE_SIZE = 12  # commands per page of a category


def module_of(root_name: str) -> str:
    """Catalog module of a root command (core for /help, /about, /dashboard ...)."""
    return COMMAND_TO_MODULE.get(root_name.lower(), CORE_KEY)


def module_name(key: str) -> str:
    return CORE_NAME if key == CORE_KEY else MODULE_CATALOG.get(key, {}).get("name", key.title())


def tree(lines: List[str]) -> str:
    return "\n".join(f"{EMOJI_REPLY if i == len(lines) - 1 else EMOJI_REPLYCONT} {line}" for i, line in enumerate(lines))


def leaf_commands(bot: commands.Bot) -> List[app_commands.Command]:
    """Every runnable slash command (subcommands flattened), sorted by qualified name."""
    out: List[app_commands.Command] = []

    def walk(cmd: object) -> None:
        if isinstance(cmd, app_commands.Group):
            for sub in cmd.commands:
                walk(sub)
        elif isinstance(cmd, app_commands.Command):
            out.append(cmd)

    for cmd in bot.tree.get_commands():
        walk(cmd)
    return sorted(out, key=lambda c: c.qualified_name)


def commands_by_module(bot: commands.Bot) -> Dict[str, List[app_commands.Command]]:
    groups: Dict[str, List[app_commands.Command]] = {}
    for cmd in leaf_commands(bot):
        groups.setdefault(module_of(cmd.qualified_name.split()[0]), []).append(cmd)
    return groups


def permission_text(cmd: app_commands.Command) -> str:
    from utils.permissions import describe_key

    module = module_of(cmd.qualified_name.split()[0])
    try:
        return describe_key(module, cmd.qualified_name)
    except Exception:
        return "Everyone"


def module_order(groups: Dict[str, List[app_commands.Command]]) -> List[str]:
    keys = [k for k in MODULE_CATALOG if k in groups]
    if CORE_KEY in groups:
        keys.append(CORE_KEY)
    return keys


class HelpView(discord.ui.LayoutView):
    """The command hub: a module picker, that module's commands (paged), and a support link when one is set."""

    def __init__(self, bot: commands.Bot, author_id: int, module: Optional[str] = None) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.author_id = author_id
        self.groups = commands_by_module(bot)
        self.module = module
        self.page = 0
        self.build()

    def build(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        if self.module is None:
            lines = [f"**{module_name(k)}**: {len(self.groups[k])} command{'s' if len(self.groups[k]) != 1 else ''}"
                     for k in module_order(self.groups)]
            container.add_item(discord.ui.TextDisplay(
                "## Dexel Help\nPick a module below to see its commands, or run `/help command:<name>`.\n"
                "Admins turn modules on and off with `/dashboard`.\n\n" + tree(lines)
            ))
        else:
            cmds = self.groups.get(self.module, [])
            pages = max(1, (len(cmds) + PAGE_SIZE - 1) // PAGE_SIZE)
            self.page = min(self.page, pages - 1)
            chunk = cmds[self.page * PAGE_SIZE:(self.page + 1) * PAGE_SIZE]
            lines = [f"`/{c.qualified_name}`: {c.description}" for c in chunk]
            info = MODULE_CATALOG.get(self.module, {}).get("description", "")
            header = f"## {module_name(self.module)}" + (f"\n{info}" if info else "")
            footer = f"\n-# Page {self.page + 1} of {pages}" if pages > 1 else ""
            container.add_item(discord.ui.TextDisplay(f"{header}\n\n{tree(lines)}{footer}"[:3900]))

        container.add_item(discord.ui.Separator(visible=True))
        select = discord.ui.Select(placeholder="Pick a module", min_values=1, max_values=1)
        select.add_option(label="Overview", value="__home__", default=self.module is None)
        for key in module_order(self.groups)[:24]:
            select.add_option(label=module_name(key)[:100], value=key, default=key == self.module)
        select.callback = self._on_select
        container.add_item(discord.ui.ActionRow(select))

        buttons: List[discord.ui.Item] = []
        if self.module is not None and len(self.groups.get(self.module, [])) > PAGE_SIZE:
            prev_btn = discord.ui.Button(label="Prev", style=discord.ButtonStyle.secondary, disabled=self.page == 0)
            prev_btn.callback = self._on_prev
            next_btn = discord.ui.Button(label="Next", style=discord.ButtonStyle.secondary)
            next_btn.callback = self._on_next
            buttons += [prev_btn, next_btn]
        if config.GUILD_INVITE_LINK:
            buttons.append(discord.ui.Button(label="Support Server", style=discord.ButtonStyle.link,
                                             url=config.GUILD_INVITE_LINK))
        if buttons:  # an empty ActionRow is rejected by Discord
            container.add_item(discord.ui.ActionRow(*buttons))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Run `/help` to open your own help menu.", ephemeral=True)
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction) -> None:
        value = (interaction.data or {}).get("values", ["__home__"])[0]
        self.module = None if value == "__home__" else value
        self.page = 0
        self.build()
        await interaction.response.edit_message(view=self)

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        self.build()
        await interaction.response.edit_message(view=self)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        self.page += 1
        self.build()
        await interaction.response.edit_message(view=self)


def build_command_view(cmd: app_commands.Command) -> discord.ui.LayoutView:
    """One command: description, options, who may run it."""
    view = discord.ui.LayoutView(timeout=120)
    container = discord.ui.Container(accent_color=COLOR_DEFAULT)
    usage = " ".join([f"/{cmd.qualified_name}"] + [
        f"<{p.name}>" if p.required else f"[{p.name}]" for p in cmd.parameters
    ])
    overview = [
        f"**Module:** {module_name(module_of(cmd.qualified_name.split()[0]))}",
        f"**Who can use it:** {permission_text(cmd)}",
        f"**Usage:** `{usage}`",
    ]
    container.add_item(discord.ui.TextDisplay(f"## /{cmd.qualified_name}\n{cmd.description}\n\n{tree(overview)}"))
    if cmd.parameters:
        lines = [f"`{p.name}` ({'required' if p.required else 'optional'}): {p.description}" for p in cmd.parameters]
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay(("**Options**\n" + tree(lines))[:3900]))
    view.add_item(container)
    return view


class Help(commands.Cog):
    """Interactive help system."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def command_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        needle = current.lower().lstrip("/")
        return [
            app_commands.Choice(name=f"/{c.qualified_name}"[:100], value=c.qualified_name)
            for c in leaf_commands(self.bot)
            if needle in c.qualified_name.lower()
        ][:25]

    @app_commands.command(name="help", description="Browse Dexel's commands or look up a specific one.")
    @command_cooldown(1, 3.0)
    @app_commands.describe(command="A specific command to look up.")
    @app_commands.autocomplete(command=command_autocomplete)
    async def help_command(self, interaction: discord.Interaction, command: Optional[str] = None) -> None:
        if command:
            wanted = command.strip().lstrip("/").lower()
            match = next((c for c in leaf_commands(self.bot) if c.qualified_name.lower() == wanted), None)
            if match:
                await interaction.response.send_message(view=build_command_view(match))
                return
        await interaction.response.send_message(view=HelpView(self.bot, interaction.user.id))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Help(bot))
