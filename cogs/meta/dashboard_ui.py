"""/dashboard: a public admin panel with a page selector on every page.

Pages: Home and Server settings are Components V2 cards; Modules (with a page per module and
per command scope) is a classic embed because it needs inline fields. Discord can't turn a V2
message back into an embed, so switching between the two kinds replaces the message.
"""

import logging
from typing import Any, Dict, List, Optional, Tuple, Union

import discord
from discord.ext import commands

from utils.command_gate import MODULE_CATALOG, _channel_ids, _rule_enabled
from utils.config_cache import ConfigCacheManager
from utils.gates import set_config_gate, set_module_commands_enabled, update_command_rules
from utils.onboarding import get_db, is_server_admin
from utils.rules_helper import GenericRulesModal, fetch_and_parse_channel_rules
from utils.icons import icon, text_icon
from utils.ui import (
    COLOR_DEFAULT,
    EMOJI_REPLY,
    ModernV2LayoutView,
    back_button,
    close_button,
    confirm_in_place,
    icon_button,
    module_header,
    notice_line,
    toggle_button,
)

logger = logging.getLogger("dexel.dashboard")

PAGES = (
    ("home", "Home", "What's enabled in this server"),
    ("modules", "Modules", "Enable or disable modules, commands and channels"),
    ("settings", "Server settings", "Rules, about server, word filter, voice transcripts"),
)
FEATURES_EXPLAINER = "Things I do on my own, without anyone running a command (like posting welcome cards or logging deleted messages)."
COMMANDS_EXPLAINER = "Whether members can use the module's slash commands and buttons, and in which channels."
CENSOR_MODES = (
    ("off", "Disabled", "Show text as-is."),
    ("censored", "Mask", "Swap letters for asterisks (f***)."),
    ("clean", "Replace", "Replace the word with [censored]."),
)
CENSOR_LABELS = {key: label for key, label, _ in CENSOR_MODES}
RULE_CHANNEL_TYPES = [
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.voice,
    discord.ChannelType.forum,
    discord.ChannelType.category,
]
MODULE_SCOPE = "__module__"


def _state(enabled: bool) -> str:
    return f"{text_icon('check')} Enabled" if enabled else f"{text_icon('close')} Disabled"


def _mentions(ids: List[int], limit: int = 15) -> str:
    text = ", ".join(f"<#{c}>" for c in ids[:limit])
    return text + (f" and {len(ids) - limit} more" if len(ids) > limit else "")


def describe_rule(rule: Any) -> Tuple[bool, List[int], List[int]]:
    """(enabled, allowed channel ids, blocked channel ids) for a module or command rule."""
    allowed, denied = _channel_ids(rule, "allowed_channels", "disallowed_channels")
    return _rule_enabled(rule) if rule is not None else True, sorted(allowed), sorted(denied)


def where_text(allowed: List[int], denied: List[int]) -> str:
    if allowed and denied:
        return f"Only in {_mentions(allowed)}, except {_mentions(denied)}"
    if allowed:
        return f"Only in {_mentions(allowed)}"
    if denied:
        return f"Everywhere except {_mentions(denied)}"
    return "All channels"


def build_rule(enabled: bool, allowed: List[int], denied: List[int]) -> Optional[Dict[str, Any]]:
    """Stored rule shape; None (delete the rule) when it matches the default of enabled everywhere."""
    if enabled and not allowed and not denied:
        return None
    return {
        "enabled": enabled,
        "allowed_channels": [str(c) for c in allowed],
        "disallowed_channels": [str(c) for c in denied],
    }


def module_commands(bot: commands.Bot, mod_key: str) -> List[str]:
    """Qualified names of every slash command in a module (subcommands of groups, not the group itself)."""
    names: List[str] = []
    for root in MODULE_CATALOG[mod_key]["commands"]:
        cmd = bot.tree.get_command(root)
        if cmd is None:
            continue
        subs = [c.qualified_name for c in getattr(cmd, "walk_commands", lambda: [])() if isinstance(c, discord.app_commands.Command)]
        names.extend(subs or [cmd.qualified_name])
    return names


def split_modules(gates: Dict[str, bool]) -> Tuple[List[str], List[str]]:
    """(enabled, disabled) module names, decided by each module's automatic-features switch (configGate)."""
    enabled: List[str] = []
    disabled: List[str] = []
    for key, info in MODULE_CATALOG.items():
        if not info.get("has_config_gate"):
            continue
        active = bool(gates.get(key, info.get("default_config_gate", False)))
        (enabled if active else disabled).append(info["name"])
    return enabled, disabled


# =============================================================================
# Shared state and navigation
# =============================================================================

class DashboardState:
    """Where the opener is in the dashboard; carried across the message swaps between page kinds."""

    def __init__(self, bot: commands.Bot, guild: discord.Guild, user_id: int) -> None:
        self.bot = bot
        self.guild = guild
        self.user_id = user_id
        self.page = "home"
        self.module: Optional[str] = None
        self.scope: Optional[str] = None  # MODULE_SCOPE or a qualified command name
        self.notice: Optional[str] = None

    def go(self, page: str, module: Optional[str] = None, scope: Optional[str] = None) -> None:
        self.page, self.module, self.scope, self.notice = page, module, scope, None


AnyPanel = Union["HomePanel", "SettingsPanel", "ModulesPanel"]


async def build_page(state: DashboardState) -> Tuple[AnyPanel, Optional[discord.Embed]]:
    """The panel for the state's current page; the embed is None for V2 pages."""
    if state.page == "modules":
        panel = ModulesPanel(state)
        return panel, await panel.build()
    panel = SettingsPanel(state) if state.page == "settings" else HomePanel(state)
    await panel.build()
    return panel, None


async def open_page(interaction: discord.Interaction, state: DashboardState, current: Any) -> None:
    """Show the state's page from the panel the click came from: edit the message when the page
    kind (V2 or embed) matches, otherwise post the new page and delete the old message."""
    panel, embed = await build_page(state)
    current_is_v2 = isinstance(current, discord.ui.LayoutView)
    target_is_v2 = embed is None
    payload: Dict[str, Any] = {"view": panel} if target_is_v2 else {"embed": embed, "view": panel}

    if current_is_v2 == target_is_v2:
        if interaction.response.is_done():
            await interaction.edit_original_response(**payload)
        else:
            await interaction.response.edit_message(**payload)
        panel.message = interaction.message
        return

    old = interaction.message
    if interaction.response.is_done():
        panel.message = await interaction.followup.send(wait=True, **payload)
    else:
        await interaction.response.send_message(**payload)
        panel.message = await interaction.original_response()
    current.stop()
    try:
        if old:
            await old.delete()
    except discord.HTTPException as e:
        logger.debug(f"Could not delete replaced dashboard message: {e}")


async def _check_opener(state: DashboardState, interaction: discord.Interaction) -> bool:
    if interaction.user.id != state.user_id:
        await interaction.response.send_message("This dashboard belongs to someone else. Run `/dashboard` to open your own.", ephemeral=True)
        return False
    if not is_server_admin(interaction.user):
        await interaction.response.send_message("You need **Manage Server** to change these settings.", ephemeral=True)
        return False
    return True


def _nav_select(state: DashboardState, panel: Any, row: Optional[int] = None) -> discord.ui.Select:
    select = discord.ui.Select(
        placeholder="Go to page…",
        options=[discord.SelectOption(label=label, value=key, description=desc, default=key == state.page) for key, label, desc in PAGES],
        row=row,
    )

    async def _on_nav(interaction: discord.Interaction) -> None:
        state.go(select.values[0])
        await open_page(interaction, state, panel)

    select.callback = _on_nav
    return select


class _V2Panel(ModernV2LayoutView):
    def __init__(self, state: DashboardState) -> None:
        super().__init__(timeout=900)
        self.state = state
        self.bot = state.bot
        self.guild = state.guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _check_opener(self.state, interaction)

    def _button(self, label: str, callback, style: discord.ButtonStyle = discord.ButtonStyle.secondary,
                disabled: bool = False, icon_name: str = "settings") -> discord.ui.Button:
        return icon_button(label, icon_name, style, callback, disabled=disabled)

    def _avatar(self) -> Optional[str]:
        user = getattr(self.bot, "user", None)
        avatar = getattr(user, "display_avatar", None) if user else None
        return avatar.url if avatar else None

    async def _go_home(self, interaction: discord.Interaction) -> None:
        self.state.go("home")
        await open_page(interaction, self.state, self)

    @staticmethod
    def _row(*items: discord.ui.Item) -> discord.ui.ActionRow:
        row = discord.ui.ActionRow()
        for item in items:
            row.add_item(item)
        return row


# =============================================================================
# Home (V2)
# =============================================================================

class HomePanel(_V2Panel):
    def __init__(self, state: DashboardState) -> None:
        super().__init__(state)
        self.gates: Dict[str, bool] = {}

    async def build(self) -> None:
        db = get_db(self.bot)
        if db:
            try:
                self.gates = await db.get_guild_config_gate_status(self.guild.id)
            except Exception as e:
                logger.warning(f"Dashboard home load failed for {self.guild.id}: {e}")
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        enabled, disabled = split_modules(self.gates)
        total = len(enabled) + len(disabled)
        status = (
            f"**{len(enabled)} of {total} modules are on.** Use the menu below to manage modules and server settings."
            if enabled else
            "**No modules are on yet.** Open Modules from the menu below to turn some on."
        )
        container.add_item(module_header(
            "Dexel Dashboard", None, status,
            subtitle=f"Your control panel for Dexel in {self.guild.name}.",
            thumbnail_url=self._avatar(),
        ))
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay(f"**Enabled**\n{EMOJI_REPLY} {', '.join(enabled) or 'Nothing yet'}"))
        container.add_item(discord.ui.TextDisplay(f"**Disabled**\n{EMOJI_REPLY} {', '.join(disabled) or 'Nothing'}"))
        if self.state.notice:
            container.add_item(notice_line(self.state.notice))
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(self._row(_nav_select(self.state, self)))
        container.add_item(self._row(close_button()))
        container.add_item(discord.ui.Separator(visible=True))
        from utils.onboarding import AI_CHANNEL_STEPS
        container.add_item(discord.ui.TextDisplay(
            "\n".join(f"-# {line}" for line in AI_CHANNEL_STEPS.split("\n"))
        ))
        self.add_item(container)


# =============================================================================
# Server settings (V2): rules, about server, word filter, voice transcripts
# =============================================================================

class SettingsPanel(_V2Panel):
    def __init__(self, state: DashboardState) -> None:
        super().__init__(state)
        self.rules_text = ""
        self.about = ""
        self.censor_mode = "off"
        self.transcribe_enabled = True
        self.load_error = False

    async def build(self) -> None:
        db = get_db(self.bot)
        self.load_error = db is None
        if db:
            try:
                self.rules_text = await db.get_server_rules(self.guild.id) or ""
                self.about = await db.get_server_info_text(self.guild.id) or ""
                self.transcribe_enabled = await db.get_guild_transcribe_setting(self.guild.id)
                from utils.censor import resolve_censor_mode
                self.censor_mode = await resolve_censor_mode(self.bot, self.guild.id)
            except Exception as e:
                self.load_error = True
                logger.warning(f"Dashboard settings load failed for {self.guild.id}: {e}")

        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        has_rules = bool(self.rules_text.strip())
        has_about = bool(self.about.strip())
        if has_rules and has_about:
            status = "**Rules and server info are set.** I use them to answer questions here."
        elif has_rules:
            status = "**Rules are set, server info isn't.** Add it with Edit about server so I can answer questions."
        elif has_about:
            status = "**Server info is set, rules aren't.** Add them with Edit rules or import them from a channel."
        else:
            status = "**Rules and server info aren't set.** Start with Edit rules, or import them from a channel."
        container.add_item(module_header(
            "Server settings", None, status,
            subtitle="Rules, server info, word filter and voice transcripts.",
            thumbnail_url=self._avatar(),
        ))
        if self.state.notice:
            container.add_item(notice_line(self.state.notice))
        if self.load_error:
            container.add_item(discord.ui.TextDisplay("-# Couldn't load every setting; some values may be out of date."))
        container.add_item(discord.ui.Separator(visible=True))

        # Rules
        rules_text = (
            f"**Rules**: {f'Set ({len(self.rules_text):,} characters)' if has_rules else 'Not set'}\n"
            "-# Your server's official rules. I use them to answer questions about the rules, and the ticket "
            "system uses them for automatic answers. Write them yourself, or import them from your rules channel."
        )
        if has_rules:
            preview = self.rules_text[:300] + ("…" if len(self.rules_text) > 300 else "")
            rules_text += f"\n```md\n{preview}\n```"
        container.add_item(discord.ui.TextDisplay(rules_text))
        container.add_item(self._row(
            self._button("Edit rules", self._on_edit_rules, icon_name="edit",
                         style=discord.ButtonStyle.primary if not has_rules else discord.ButtonStyle.secondary),
            self._button("Clear rules", self._on_clear_rules, icon_name="trash",
                         style=discord.ButtonStyle.danger, disabled=not has_rules),
        ))
        import_select = discord.ui.ChannelSelect(
            placeholder="Import rules from a channel…",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news, discord.ChannelType.public_thread],
            min_values=1, max_values=1,
        )
        import_select.callback = self._make_import_callback(import_select)
        container.add_item(self._row(import_select))
        container.add_item(discord.ui.Separator(visible=True))

        # About server
        container.add_item(discord.ui.TextDisplay(
            f"**About server**: {'Set' if has_about else 'Not set'}\n"
            "-# Background about your server (what it's about, key channels, events, FAQs) that I use to answer questions."
        ))
        container.add_item(self._row(self._button(
            "Edit about server", self._on_edit_about, icon_name="edit",
            style=discord.ButtonStyle.primary if (has_rules and not has_about) else discord.ButtonStyle.secondary,
        )))
        container.add_item(discord.ui.Separator(visible=True))

        # Word filter
        container.add_item(discord.ui.TextDisplay(
            f"**Word filter**: {CENSOR_LABELS.get(self.censor_mode, 'Disabled')}\n"
            "-# How I show swear words and slurs in my replies, starboard posts, music titles and more. "
            "Moderation logs always keep the original text."
        ))
        censor_select = discord.ui.Select(
            placeholder="Word filter…",
            options=[
                discord.SelectOption(label=label, value=key, description=desc, default=key == self.censor_mode)
                for key, label, desc in CENSOR_MODES
            ],
        )
        censor_select.callback = self._make_censor_callback(censor_select)
        container.add_item(self._row(censor_select))
        container.add_item(discord.ui.Separator(visible=True))

        # Voice transcripts
        container.add_item(discord.ui.TextDisplay(
            f"**Voice transcripts**: {_state(self.transcribe_enabled)}\n"
            "-# Automatically transcribe voice messages sent in this server."
        ))
        container.add_item(self._row(toggle_button("Voice transcripts", self.transcribe_enabled, self._on_toggle_transcribe)))
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(self._row(_nav_select(self.state, self)))
        container.add_item(self._row(back_button(self._go_home)))
        self.add_item(container)

    async def _refresh(self, interaction: discord.Interaction, notice: Optional[str] = None) -> None:
        self.state.go("settings")
        self.state.notice = notice
        await open_page(interaction, self.state, self)

    async def save_rules(self, interaction: discord.Interaction, text: str) -> None:
        db = get_db(self.bot)
        if db:
            await db.set_server_rules(self.guild.id, text, interaction.user.id)
            ConfigCacheManager.clear_api_cache(self.guild.id)
        await self._refresh(interaction, "Rules saved." if text else "Rules cleared.")

    async def _on_edit_rules(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(GenericRulesModal(self.rules_text, on_save_callback=self.save_rules))

    async def _on_clear_rules(self, interaction: discord.Interaction) -> None:
        confirmed = await confirm_in_place(
            interaction,
            "This deletes the saved rules. I and the ticket system stop using them.",
            confirm_label="Clear rules",
            title="Clear rules?",
        )
        if not confirmed:
            await self._refresh(interaction)
            return
        await self.save_rules(interaction, "")

    def _make_import_callback(self, select: discord.ui.ChannelSelect):
        async def callback(interaction: discord.Interaction) -> None:
            await interaction.response.defer()
            channel = interaction.guild.get_channel_or_thread(select.values[0].id) if interaction.guild else None
            perms = channel.permissions_for(interaction.user) if channel is not None and hasattr(channel, "permissions_for") else None
            if not perms or not (perms.view_channel and perms.read_message_history):
                await interaction.followup.send("You can't read that channel, so I can't import rules from it.", ephemeral=True)
                return
            try:
                parsed, _ = await fetch_and_parse_channel_rules(channel, limit=20)
            except Exception as e:
                await interaction.followup.send(f"Couldn't read rules from that channel: {e}", ephemeral=True)
                return
            if not parsed:
                await interaction.followup.send("I couldn't find any rules in the last 20 messages of that channel.", ephemeral=True)
                return
            await self.save_rules(interaction, parsed)
        return callback

    async def _on_edit_about(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(AboutServerModal(self, self.about))

    def _make_censor_callback(self, select: discord.ui.Select):
        async def callback(interaction: discord.Interaction) -> None:
            db = get_db(self.bot)
            mode = select.values[0]
            if db and hasattr(db, "set_guild_censor_mode"):
                await db.set_guild_censor_mode(self.guild.id, mode)
            else:
                from utils.censor import set_cached_censor_mode
                set_cached_censor_mode(self.guild.id, mode)
            await self._refresh(interaction, f"Word filter set to {CENSOR_LABELS.get(mode, mode)}.")
        return callback

    async def _on_toggle_transcribe(self, interaction: discord.Interaction) -> None:
        db = get_db(self.bot)
        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return
        await db.set_guild_transcribe_setting(self.guild.id, not self.transcribe_enabled)
        ConfigCacheManager.clear_api_cache(self.guild.id)
        ConfigCacheManager.invalidate_guild(self.bot, self.guild.id, "transcribe")
        await self._refresh(
            interaction,
            "Voice transcripts turned off." if self.transcribe_enabled else "Voice transcripts turned on.",
        )


class AboutServerModal(discord.ui.Modal, title="About server"):
    """Free-text description of the server that Dexel's AI uses as background knowledge."""

    about_input = discord.ui.TextInput(
        label="What should Dexel know about this server?",
        style=discord.TextStyle.paragraph,
        placeholder="What the community is about, key channels, events, FAQs...",
        max_length=2000,
        required=False,
    )

    def __init__(self, panel: SettingsPanel, current: str = "") -> None:
        super().__init__()
        self.panel = panel
        if current:
            self.about_input.default = current

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not is_server_admin(interaction.user):
            await interaction.response.send_message("You need **Manage Server** to edit this.", ephemeral=True)
            return
        db = get_db(self.panel.bot)
        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return
        await db.set_server_info(interaction.guild.id, self.about_input.value.strip(), interaction.user.id)
        ConfigCacheManager.clear_api_cache(interaction.guild.id)
        await self.panel._refresh(interaction, "About server saved.")


# =============================================================================
# Modules (embed): module list, module page, command/channel rule editor
# =============================================================================

class ModulesPanel(discord.ui.View):
    def __init__(self, state: DashboardState) -> None:
        super().__init__(timeout=900)
        self.state = state
        self.bot = state.bot
        self.guild = state.guild
        self.message: Optional[discord.Message] = None
        self.gates: Dict[str, bool] = {}
        self.module_rules: Dict[str, Any] = {}
        self.command_rules: Dict[str, Any] = {}
        self.load_error = False

    @property
    def module(self) -> Optional[str]:
        return self.state.module

    @property
    def scope(self) -> Optional[str]:
        return self.state.scope

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _check_opener(self.state, interaction)

    async def on_timeout(self) -> None:
        for item in self.children:
            if not (isinstance(item, discord.ui.Button) and item.style is discord.ButtonStyle.link):
                item.disabled = True
        try:
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass

    async def _goto(self, interaction: discord.Interaction, module: Optional[str] = None, scope: Optional[str] = None) -> None:
        self.state.go("modules", module=module, scope=scope)
        await open_page(interaction, self.state, self)

    async def build(self) -> discord.Embed:
        db = get_db(self.bot)
        self.load_error = db is None
        if db:
            try:
                self.gates = await db.get_guild_config_gate_status(self.guild.id)
                rules = await db.get_guild_command_rules(self.guild.id)
                self.module_rules = rules.get("modules", {}) or {}
                self.command_rules = rules.get("commands", {}) or {}
            except Exception as e:
                self.load_error = True
                logger.warning(f"Dashboard modules load failed for {self.guild.id}: {e}")

        self.clear_items()
        self.add_item(_nav_select(self.state, self, row=0))
        if self.module in MODULE_CATALOG and self.scope:
            embed = self._build_scope()
        elif self.module in MODULE_CATALOG:
            embed = self._build_module()
        else:
            embed = self._build_list()
        if self.load_error:
            embed.add_field(name="⚠️ Couldn't load settings", value="Some values may be out of date. Try again in a moment.", inline=False)
        return embed

    def _embed(self, title: str, description: str) -> discord.Embed:
        return discord.Embed(title=title, description=description, color=COLOR_DEFAULT)

    def _button(self, label: str, callback, row: int, style: discord.ButtonStyle = discord.ButtonStyle.secondary,
                disabled: bool = False, icon_name: str = "settings") -> None:
        btn = discord.ui.Button(label=label[:80], style=style, row=row, disabled=disabled, emoji=icon(icon_name))
        btn.callback = callback
        self.add_item(btn)

    async def _to_home(self, interaction: discord.Interaction) -> None:
        self.state.go("home")
        await open_page(interaction, self.state, self)

    def _feature_on(self, mod_key: str) -> bool:
        return bool(self.gates.get(mod_key, MODULE_CATALOG[mod_key].get("default_config_gate", False)))

    def _module_select(self, row: int) -> None:
        select = discord.ui.Select(
            placeholder="Open a module…",
            options=[
                discord.SelectOption(label=info["name"][:100], value=key, default=key == self.module)
                for key, info in list(MODULE_CATALOG.items())[:25]
            ],
            row=row,
        )

        async def _on_pick(interaction: discord.Interaction) -> None:
            await self._goto(interaction, module=select.values[0])

        select.callback = _on_pick
        self.add_item(select)

    # ------------------------------------------------------------------ module list

    def _build_list(self) -> discord.Embed:
        embed = self._embed(
            "Modules",
            "Each module can have two switches:\n"
            f"**Automatic features:** {FEATURES_EXPLAINER}\n"
            f"**Commands:** {COMMANDS_EXPLAINER}\n\n"
            "Open a module below to change either one, or to limit any of its commands to certain channels.",
        )
        for key, info in MODULE_CATALOG.items():
            cmds_on, allowed, denied = describe_rule(self.module_rules.get(key))
            lines = []
            if info.get("has_config_gate"):
                lines.append(f"Automatic: {_state(self._feature_on(key))}")
            lines.append(f"Commands: {_state(cmds_on)}")
            if allowed or denied:
                lines.append(f"{text_icon('channel')} Channel limits")
            embed.add_field(name=info["name"], value="\n".join(lines), inline=True)
        self._module_select(row=1)
        self._button("Back", self._to_home, row=2, icon_name="return")
        return embed

    # ------------------------------------------------------------------ module page

    def _command_status(self, name: str) -> str:
        enabled, allowed, denied = describe_rule(self.command_rules.get(name))
        if not enabled:
            return "Disabled"
        return "Enabled · limited channels" if (allowed or denied) else "Enabled"

    def _build_module(self) -> discord.Embed:
        key = self.module
        info = MODULE_CATALOG[key]
        has_cfg = info.get("has_config_gate", False)
        cmds_on, allowed, denied = describe_rule(self.module_rules.get(key))
        explain = (f"**Automatic features:** {FEATURES_EXPLAINER}\n" if has_cfg else "") + f"**Commands:** {COMMANDS_EXPLAINER}"
        embed = self._embed(info["name"], f"{info['description']}\n\n{explain}")
        if has_cfg:
            embed.add_field(name="Automatic features", value=_state(self._feature_on(key)), inline=True)
        embed.add_field(name="Commands", value=_state(cmds_on), inline=True)
        embed.add_field(name="Channels", value=where_text(allowed, denied)[:1024], inline=True)

        names = module_commands(self.bot, key)
        if names:
            lines = [f"`/{n}`: {self._command_status(n)}" for n in names]
            embed.add_field(name="Commands in this module", value="\n".join(lines)[:1024], inline=False)
        if has_cfg:
            still_work = ", ".join(f"/{c}" for c in [info.get("config_command"), *info.get("config_gate_exempt", [])])
            embed.set_footer(text=f"While automatic features are disabled, only {still_work} work in this module.")

        self._module_select(row=1)
        scope_select = discord.ui.Select(
            placeholder="Limit or disable a command…",
            options=[discord.SelectOption(label=f"All {info['name']} commands"[:100], value=MODULE_SCOPE, description="Rules for the whole module")]
            + [discord.SelectOption(label=f"/{n}"[:100], value=n, description=self._command_status(n)[:100]) for n in names[:24]],
            row=2,
        )

        async def _on_scope(interaction: discord.Interaction) -> None:
            await self._goto(interaction, module=key, scope=scope_select.values[0])

        scope_select.callback = _on_scope
        self.add_item(scope_select)

        if has_cfg:
            features_on = self._feature_on(key)
            self._button(
                "Turn off automatic features" if features_on else "Turn on automatic features",
                self._toggle_features, row=3,
                style=discord.ButtonStyle.secondary if features_on else discord.ButtonStyle.success,
                disabled=self.load_error, icon_name="power",
            )
        self._button(
            f"Commands: {'On' if cmds_on else 'Off'}",
            self._toggle_module_commands, row=3,
            disabled=self.load_error, icon_name="check" if cmds_on else "close",
        )
        self._button("Back", self._to_list, row=3, icon_name="return")
        return embed

    async def _to_list(self, interaction: discord.Interaction) -> None:
        await self._goto(interaction)

    async def _toggle_features(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await set_config_gate(self.bot, self.guild.id, **{self.module: not self._feature_on(self.module)})
        await self._goto(interaction, module=self.module)

    async def _toggle_module_commands(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        enabled, _, _ = describe_rule(self.module_rules.get(self.module))
        await set_module_commands_enabled(self.bot, self.guild.id, self.module, not enabled)
        await self._goto(interaction, module=self.module)

    # ------------------------------------------------------------------ module / command rule editor

    def _scope_rule(self) -> Any:
        if self.scope == MODULE_SCOPE:
            return self.module_rules.get(self.module)
        return self.command_rules.get(self.scope)

    async def _save_scope_rule(self, interaction: discord.Interaction, enabled: bool, allowed: List[int], denied: List[int]) -> None:
        await interaction.response.defer()
        rule = build_rule(enabled, allowed, denied)
        if self.scope == MODULE_SCOPE:
            await update_command_rules(self.bot, self.guild.id, modules={self.module: rule})
        else:
            await update_command_rules(self.bot, self.guild.id, commands_rules={self.scope: rule})
        await self._goto(interaction, module=self.module, scope=self.scope)

    def _build_scope(self) -> discord.Embed:
        info = MODULE_CATALOG[self.module]
        is_module = self.scope == MODULE_SCOPE
        enabled, allowed, denied = describe_rule(self._scope_rule())
        title = f"{info['name']}: all commands" if is_module else f"/{self.scope}"
        embed = self._embed(
            title,
            ("Rules here apply to every command in this module." if is_module else f"Rules here apply only to `/{self.scope}`, on top of the {info['name']} module's rules.")
            + "\n\nUse the menus to choose where it can be used. **Only allow in** limits it to those channels; "
            "**Block in** stops it there. Picking a category covers every channel inside it. "
            "Leave both empty to allow it everywhere.",
        )
        embed.add_field(name="Status", value=_state(enabled), inline=True)
        embed.add_field(name="Only allowed in", value=_mentions(allowed)[:1024] if allowed else "All channels", inline=True)
        embed.add_field(name="Blocked in", value=_mentions(denied)[:1024] if denied else "No channels", inline=True)

        def _defaults(ids: List[int]) -> List[discord.SelectDefaultValue]:
            return [discord.SelectDefaultValue(id=c, type=discord.SelectDefaultValueType.channel) for c in ids[:25]]

        allow_select = discord.ui.ChannelSelect(
            placeholder="Only allow in… (empty = all channels)",
            channel_types=RULE_CHANNEL_TYPES, min_values=0, max_values=25,
            default_values=_defaults(allowed), row=1, disabled=self.load_error,
        )
        deny_select = discord.ui.ChannelSelect(
            placeholder="Block in… (empty = no channels)",
            channel_types=RULE_CHANNEL_TYPES, min_values=0, max_values=25,
            default_values=_defaults(denied), row=2, disabled=self.load_error,
        )

        async def _on_allow(interaction: discord.Interaction) -> None:
            await self._save_scope_rule(interaction, enabled, [c.id for c in allow_select.values], denied)

        async def _on_deny(interaction: discord.Interaction) -> None:
            await self._save_scope_rule(interaction, enabled, allowed, [c.id for c in deny_select.values])

        async def _on_toggle(interaction: discord.Interaction) -> None:
            await self._save_scope_rule(interaction, not enabled, allowed, denied)

        async def _on_reset(interaction: discord.Interaction) -> None:
            await self._save_scope_rule(interaction, True, [], [])

        async def _on_back(interaction: discord.Interaction) -> None:
            await self._goto(interaction, module=self.module)

        allow_select.callback = _on_allow
        deny_select.callback = _on_deny
        self.add_item(allow_select)
        self.add_item(deny_select)
        self._button(
            "Turn off" if enabled else "Turn on", _on_toggle, row=3,
            style=discord.ButtonStyle.secondary if enabled else discord.ButtonStyle.success,
            disabled=self.load_error, icon_name="power",
        )
        self._button("Reset to enabled everywhere", _on_reset, row=3, icon_name="reset",
                     disabled=self.load_error or (enabled and not allowed and not denied))
        self._button("Back", _on_back, row=3, icon_name="return")
        return embed


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
