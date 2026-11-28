"""Setup panel toolkit for ``/<module> setup``.

Layout policy (a guide, not a cage; see AGENTS.md "Setup panels"):

    Home page ("<Module> Setup"): status sentence, a short practical "how it works", then
        row 1  [Settings] [Turn on/off] (+ module extras) [More]
        row 2  [1-click setup] [Step by step]           (only when the module has a target stage)
    Settings page: settings grid (one row per setting, edit button on the right), selects, then
        row 3  [Home] [Back] [Prev] [Next]              (Home is blue and on every page but home)

Turn on is green, Turn off is red. No Close button. Panels are public; after a change the panel
re-renders in place and ``send_result`` sends a separate ephemeral message saying what happened.

Subclass ``SetupPanel``: set ``module``/``title``/``about`` and define ``status()`` and
``page_settings()`` (plus any ``page_<name>``). Override ``page_home`` only when a module needs more.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import discord

from utils import theme as _theme
from utils.modules import FieldError, get_spec
from utils.modules.stage import StageContext, StagePlan, build_plan
from utils.theme import Theme
from utils.ui import (
    COLOR_DEFAULT,
    ModernModal,
    ModernV2LayoutView,
    confirm_in_place,
    icon_button,
    master_toggle_button,
    module_header,
    nav_row,
)

logger = logging.getLogger("dexel.setup_panel")


def _get_db(bot: Any) -> Any:
    db = getattr(bot, "db_manager", None)
    if db is None and getattr(bot, "db_pool", None) is not None:
        from utils.db import DatabaseManager

        db = DatabaseManager(bot.db_pool)
    return db


# --- result messages and text helpers (themed when a module passes `theme=`, see utils/theme.py) --------

def result_view(text: str, ok: bool = True, theme: Optional[Theme] = None) -> discord.ui.LayoutView:
    return _theme.result_view(text, ok, theme)


async def send_result(interaction: discord.Interaction, text: str, ok: bool = True,
                      theme: Optional[Theme] = None) -> None:
    """Separate ephemeral message describing what just happened (or why it didn't)."""
    await _theme.send_result(interaction, text, ok, theme)


def tree(lines: Sequence[str], theme: Optional[Theme] = None) -> str:
    """Lines joined with the reply-tree icons (last one gets the closing branch)."""
    return _theme.tree(lines, theme)


def settings_grid(rows: Iterable[Tuple[str, str, Optional[discord.ui.Button]]],
                  theme: Optional[Theme] = None) -> List[discord.ui.Item]:
    """One row per setting: '**Label**' then the value on a reply branch, optional edit button on the right."""
    return _theme.settings_grid(rows, theme)


# --- field modal ---------------------------------------------------------------------------

class FieldModal(ModernModal):
    def __init__(self, panel: "SetupPanel", key: str):
        field = panel.spec.field(key)
        super().__init__(title=f"Edit {field.label}"[:45])
        self.panel = panel
        self.key = key
        hint = field.help or (f"{field.min} to {field.max}" if field.kind == "int" else "")
        long_text = field.kind == "text" and (field.max_len or 0) > 100
        self.input = discord.ui.TextInput(
            label=field.label[:45],
            style=discord.TextStyle.paragraph if long_text else discord.TextStyle.short,
            placeholder=hint[:100] or None,
            default=str(panel.cfg.get(key) if panel.cfg.get(key) is not None else "")[:4000],
            max_length=field.max_len or (6 if field.kind == "int" else 400),
            required=not field.allow_empty,
        )
        self.add_item(self.input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        field = self.panel.spec.field(self.key)
        raw = self.input.value.strip()
        if field.kind == "emoji":
            ok, value_or_error = parse_emoji(raw, self.panel.guild, self.panel.bot)
            if not ok:
                await send_result(interaction, value_or_error, ok=False)
                return
            raw = value_or_error
        await self.panel.save(interaction, None, **{self.key: raw})


def parse_emoji(raw: str, guild: discord.Guild, bot: Any) -> Tuple[bool, str]:
    parsed = discord.PartialEmoji.from_str(raw)
    if parsed.is_unicode_emoji():
        return True, parsed.name
    if parsed.is_custom_emoji() and parsed.id is not None:
        if not discord.utils.get(guild.emojis, id=parsed.id) and not bot.get_emoji(parsed.id):
            return False, "Dexel can't use that emoji. Pick one from this server or a standard emoji."
        return True, str(parsed)
    return False, "That isn't an emoji. Use a standard emoji or one from this server."


# --- panel -----------------------------------------------------------------------------------

# How long setup panels and their 1-click previews keep answering presses (owner: "substantially" longer than the
# old 15 / 10 minutes, so a panel left open while someone reads or checks a channel still works).
PANEL_TIMEOUT = 7200.0

class SetupPanel(ModernV2LayoutView):
    module: str = ""
    title: str = ""
    theme: Optional[Theme] = None      # a module's look (utils/theme.py); None = Dexel's plain icons

    def __init__(self, bot: Any, author_id: int, guild: discord.Guild, cfg: Dict[str, Any]):
        super().__init__(timeout=PANEL_TIMEOUT)
        self.spec = get_spec(self.module)
        # commandGate module for install_component_gate (AFK's commands belong to "user").
        self.gate_module = getattr(type(self), "command_module", None) or self.module
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.cfg = dict(cfg)
        self.page = "home"
        self._stack: List[str] = []
        self._busy = False
        self.render()

    # --- opening ---
    @classmethod
    async def open(cls, interaction: discord.Interaction, bot: Any) -> "SetupPanel":
        cfg = await _get_db(bot).get_module_config(cls.module, interaction.guild.id)
        panel = cls(bot, interaction.user.id, interaction.guild, cfg)
        await interaction.response.send_message(view=panel)
        try:
            panel.message = await interaction.original_response()
        except discord.HTTPException:
            pass
        return panel

    @property
    def db(self) -> Any:
        return _get_db(self.bot)

    @property
    def ready(self) -> bool:
        return self.spec.ready(self.cfg)

    async def send_result(self, interaction: discord.Interaction, text: str, ok: bool = True) -> None:
        """The private result message after a change, in the panel's theme."""
        await send_result(interaction, text, ok, self.theme)

    # --- rendering ---
    def banner(self) -> Optional[discord.ui.Item]:
        """Optional item on top of every page (a themed picture). None by default."""
        return None

    def render(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        top = self.banner()
        if top is not None:
            container.add_item(top)
        for item in getattr(self, f"page_{self.page}")():
            if item is not None:
                container.add_item(item)
        self.add_item(container)
        if self.theme is not None:
            _theme.themeize(self, self.theme)

    def header(self, status: str, page: Optional[str] = None) -> discord.ui.Item:
        """'<Module> Setup' header; `page` names a sub-page ('<Module> Setup: Settings')."""
        title = f"{self.title} Setup" + (f": {page}" if page else "")
        return module_header(title, self.module, status)

    # --- default pages ---
    about: Sequence[str] = ()          # practical "how it works" lines for the home page

    def status(self) -> str:
        """Status sentence ('**Starboard is on.** ...'). Override per module."""
        if self.spec.has_gate:
            return f"**{self.title} is {'on' if self.cfg.get('enabled') else 'off'}.**"
        return f"**{self.title}**"

    def about_block(self) -> Optional[discord.ui.TextDisplay]:
        if not self.about:
            return None
        return discord.ui.TextDisplay("**How it works**\n" + tree(list(self.about)))

    def home_buttons(self) -> List[Optional[discord.ui.Item]]:
        """Row 1 of the home page. Override to add module buttons (max 5 per row)."""
        return [
            self.page_button("Settings", "settings", "settings",
                             discord.ButtonStyle.secondary if not self.ready else discord.ButtonStyle.primary),
            self.gate_button() if self.spec.has_gate else None,
            self.more_button(),
        ]

    def home_extra(self) -> List[Any]:
        """Items between the explainer and the buttons (e.g. AI's channel dropdown)."""
        return []

    def page_home(self) -> List[Any]:
        return [
            self.header(self.status()),
            self.about_block(),
            discord.ui.Separator(visible=True),
            *self.home_extra(),
            nav_row(*self.home_buttons()),
            self.casual_row() if self.spec.stage is not None else None,
        ]

    def page_settings(self) -> List[Any]:
        raise NotImplementedError

    def fmt(self, key: str) -> str:
        field = self.spec.field(key)
        value = self.cfg.get(key)
        if field.kind == "channel":
            return f"<#{value}>" if value else "Not set"
        if field.kind == "role":
            return f"<@&{value}>" if value else "Not set"
        if field.kind in ("channels", "roles", "users"):
            if not value:
                return "None"
            fmt = {"channels": "<#{}>", "roles": "<@&{}>", "users": "<@{}>"}[field.kind]
            return ", ".join(fmt.format(v) for v in value)
        if field.kind == "bool":
            return "On" if value else "Off"
        if field.kind == "choice":
            return dict(field.choices).get(str(value), str(value))
        return str(value) if value not in (None, "") else "Not set"

    # --- navigation ---
    def nav_row(self, *extra: Optional[discord.ui.Item]) -> Optional[discord.ui.ActionRow]:
        """Row 3: Home (off the home page), Back (2+ pages deep), then extras like Prev/Next."""
        buttons: List[Optional[discord.ui.Item]] = []
        if self.page != "home":
            buttons.append(icon_button("Home", "home", discord.ButtonStyle.primary, self._go_home))
        if self._stack and self._stack[-1] != "home":
            buttons.append(icon_button("Back", "return", callback=self._go_back))
        buttons.extend(extra)
        buttons = [b for b in buttons if b is not None]
        return nav_row(*buttons) if buttons else None

    def page_button(self, label: str, icon_name: str, page: str,
                    style: discord.ButtonStyle = discord.ButtonStyle.secondary) -> discord.ui.Button:
        async def go(interaction: discord.Interaction) -> None:
            await self.go(interaction, page)
        return icon_button(label, icon_name, style, go)

    async def go(self, interaction: discord.Interaction, page: str) -> None:
        if page == "home":
            self._stack = []
        elif page != self.page:
            self._stack.append(self.page)
        self.page = page
        self.render()
        await self._edit(interaction)

    async def _go_home(self, interaction: discord.Interaction) -> None:
        await self.go(interaction, "home")

    async def _go_back(self, interaction: discord.Interaction) -> None:
        self.page = self._stack.pop() if self._stack else "home"
        self.render()
        await self._edit(interaction)

    # --- updating ---
    async def _edit(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.edit_message(view=self)
        else:
            await interaction.edit_original_response(view=self)

    async def reload(self) -> None:
        self.cfg = await self.db.get_module_config(self.module, self.guild.id)

    async def refresh(self, interaction: discord.Interaction) -> None:
        await self.reload()
        self.render()
        await self._edit(interaction)

    async def rerender_message(self) -> None:
        """Re-render after a change made from another message (the 1-click preview)."""
        if self.message is None:
            return
        await self.reload()
        self.render()
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass

    async def done(self, interaction: discord.Interaction, text: str, ok: bool = True) -> None:
        await self.refresh(interaction)
        await self.send_result(interaction, text, ok)

    def invalidate(self) -> None:
        from utils.config_cache import ConfigCacheManager

        for name in self.spec.cog_names:
            cog = self.bot.get_cog(name)
            if cog is not None and hasattr(cog, "invalidate_config_cache"):
                cog.invalidate_config_cache(self.guild.id)
        ConfigCacheManager.invalidate_guild(self.bot, self.guild.id, self.module)

    def describe_change(self, key: str) -> str:
        """Result text after saving one field. Override for nicer wording."""
        return f"{self.spec.field(key).label} set to {self.fmt(key)}."

    async def save(self, interaction: discord.Interaction, text: Optional[str], **values: Any) -> None:
        """Validate + store fields, re-render, then send the result. text=None uses describe_change."""
        if self._busy:
            await interaction.response.defer()
            return
        self._busy = True
        try:
            try:
                await self.db.update_module_config(self.module, self.guild.id, **values)
            except FieldError as e:
                await self.send_result(interaction, str(e), ok=False)
                return
            self.invalidate()
            await self.refresh(interaction)
            if text is None and len(values) == 1:
                text = self.describe_change(next(iter(values)))
            await self.send_result(interaction, text or "Saved.")
            await self.after_save(interaction, values)
        finally:
            self._busy = False

    async def after_save(self, interaction: discord.Interaction, values: Dict[str, Any]) -> None:
        """Hook for follow-up warnings (e.g. Dexel can't post in the chosen channel)."""

    # --- standard controls ---
    def gate_button(self) -> discord.ui.Button:
        return master_toggle_button(bool(self.cfg.get("enabled")), self._toggle_gate)

    async def _toggle_gate(self, interaction: discord.Interaction) -> None:
        from utils.gates import set_config_gate

        if self._busy:
            await interaction.response.defer()
            return
        new = not self.cfg.get("enabled")
        if new and self.spec.gate_needs_ready and not self.ready:
            await self.send_result(interaction, f"{self.title} isn't set up yet. Use 1-click setup or set it up above first.", ok=False)
            return
        self._busy = True
        try:
            await set_config_gate(self.bot, self.guild.id, **{self.spec.gate_key: new})
            self.invalidate()
            await self.done(interaction, f"{self.title} is {'on' if new else 'off'}.")
        finally:
            self._busy = False

    def casual_row(self) -> discord.ui.ActionRow:
        """Row 2: 1-click setup (primary until the module is set up) and Step by step."""
        style = discord.ButtonStyle.secondary if self.ready else discord.ButtonStyle.primary
        return nav_row(
            icon_button("1-click setup", "wand", style, self._one_click),
            icon_button("Step by step", "list", discord.ButtonStyle.secondary, self._step_by_step),
        )

    async def _step_by_step(self, interaction: discord.Interaction) -> None:
        await self.send_result(interaction, "Step by step setup is coming soon. Use 1-click setup or the settings above.")

    async def _one_click(self, interaction: discord.Interaction) -> None:
        if self.spec.stage is None:
            await self.send_result(interaction, "1-click setup isn't available for this module yet.", ok=False)
            return
        await self.reload()
        ctx = StageContext(self.bot, self.guild, self.db, dict(self.cfg), self.module)
        plan = await build_plan(self.spec.stage, ctx)
        preview = OneClickPreviewView(self, plan)
        await interaction.response.send_message(view=preview)
        try:
            preview.message = await interaction.original_response()
        except discord.HTTPException:
            pass

    def more_button(self) -> discord.ui.Button:
        return self.page_button("More", "settings", "more")

    def page_more(self) -> List[Any]:
        return [
            self.header("Reset this module.", page="More"),
            discord.ui.TextDisplay(
                "**Reset settings** puts every setting back to its default"
                + (f" and turns {self.title} {'on' if self._gate_default() else 'off'}" if self.spec.has_gate else "")
                + f". Kept: {', '.join(f.label for f in self.spec.server_fields() if f.keep_on_reset) or 'nothing'}."
            ),
            discord.ui.Separator(visible=True),
            nav_row(
                icon_button("Reset settings", "reset", discord.ButtonStyle.danger, self._reset),
            ),
            self.nav_row(),
        ]

    async def _reset(self, interaction: discord.Interaction) -> None:
        from utils.gates import set_config_gate

        confirmed = await confirm_in_place(
            interaction,
            f"This puts every {self.title} setting back to its default"
            + (f" and turns {self.title} {'on' if self._gate_default() else 'off'}." if self.spec.has_gate else "."),
            confirm_label="Reset",
        )
        if not confirmed:
            self.render()
            await interaction.edit_original_response(view=self)
            return
        await self.db.reset_module_config(self.module, self.guild.id)
        if self.spec.has_gate:
            await set_config_gate(self.bot, self.guild.id, **{self.spec.gate_key: self._gate_default()})
        self.invalidate()
        self._stack = []
        self.page = "home"
        state = f" and {self.title} is {'on' if self._gate_default() else 'off'}" if self.spec.has_gate else ""
        await self.done(interaction, f"{self.title} settings were reset{state}.")

    def _gate_default(self) -> bool:
        """Reset means back to the default, the module's on/off included (MODULE_CATALOG default_config_gate)."""
        from utils.command_gate import CONFIG_GATE_DEFAULTS

        return bool(CONFIG_GATE_DEFAULTS.get(self.spec.gate_key, False))

    # --- field editors ---
    def edit_button(self, key: str, label: str = "Edit", icon_name: str = "edit") -> discord.ui.Button:
        field = self.spec.field(key)
        if field.kind == "bool":
            async def flip(interaction: discord.Interaction) -> None:
                await self.save(interaction, None, **{key: not self.cfg.get(key)})
            return icon_button("Turn off" if self.cfg.get(key) else "Turn on", "power", callback=flip)

        async def open_modal(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(FieldModal(self, key))
        return icon_button(label, icon_name, callback=open_modal)

    def channel_select(self, key: str, placeholder: str,
                       channel_types: Sequence[discord.ChannelType] = (discord.ChannelType.text,)) -> discord.ui.ActionRow:
        field = self.spec.field(key)
        multi = field.kind == "channels"
        current = self.cfg.get(key) or ([] if multi else None)
        defaults = [discord.Object(id=c) for c in (current if multi else [current] if current else [])]
        select = discord.ui.ChannelSelect(
            placeholder=placeholder[:150],
            channel_types=list(channel_types),
            min_values=0,
            max_values=(field.max or 25) if multi else 1,
            default_values=defaults[:25],
        )

        async def on_select(interaction: discord.Interaction) -> None:
            ids = [int(v) for v in interaction.data.get("values", [])]
            await self.save(interaction, None, **{key: ids if multi else (ids[0] if ids else None)})
        select.callback = on_select
        return nav_row(select)

    def role_select(self, key: str, placeholder: str) -> discord.ui.ActionRow:
        field = self.spec.field(key)
        multi = field.kind == "roles"
        current = self.cfg.get(key) or ([] if multi else None)
        defaults = [discord.Object(id=r) for r in (current if multi else [current] if current else [])]
        select = discord.ui.RoleSelect(
            placeholder=placeholder[:150], min_values=0,
            max_values=(field.max or 25) if multi else 1, default_values=defaults[:25],
        )

        async def on_select(interaction: discord.Interaction) -> None:
            ids = [int(v) for v in interaction.data.get("values", [])]
            await self.save(interaction, None, **{key: ids if multi else (ids[0] if ids else None)})
        select.callback = on_select
        return nav_row(select)

    def user_select(self, key: str, placeholder: str) -> discord.ui.ActionRow:
        """Multi-member picker for a `users` field."""
        field = self.spec.field(key)
        current = self.cfg.get(key) or []
        select = discord.ui.UserSelect(
            placeholder=placeholder[:150], min_values=0, max_values=field.max or 25,
            default_values=[discord.Object(id=u) for u in current][:25],
        )

        async def on_select(interaction: discord.Interaction) -> None:
            ids = [int(v) for v in interaction.data.get("values", [])]
            await self.save(interaction, None, **{key: ids})
        select.callback = on_select
        return nav_row(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await self.send_result(interaction, "Only the person who opened this panel can use it. Run the command yourself.", ok=False)
            return False
        return True


# --- 1-click preview -------------------------------------------------------------------------

class OneClickPreviewView(ModernV2LayoutView):
    """Public card listing what 1-click setup will change; Apply makes the changes."""

    def __init__(self, panel: SetupPanel, plan: StagePlan):
        super().__init__(timeout=PANEL_TIMEOUT)
        self.panel = panel
        self.plan = plan
        self.gate_module = panel.module
        self.results: Optional[List[Tuple[Any, bool, str]]] = None
        self._busy = False
        self.build()

    def _status(self) -> str:
        if self.results is not None:
            if all(ok for _, ok, _ in self.results):
                return f"**Done.** {self.panel.title} is set up."
            return "**Stopped at a step that failed.** Nothing after it was changed."
        if not self.plan.changes:
            return f"**{self.panel.title} is already set up.** Nothing to change."
        if self.plan.blocked:
            return "**Dexel needs more permissions first.** Grant them, then run 1-click setup again."
        return "**Review the changes.** Nothing happens until you press Apply."

    def build(self) -> None:
        from utils.icons import text_icon

        self.clear_items()
        c = discord.ui.Container(accent_color=COLOR_DEFAULT)
        c.add_item(module_header(f"1-click setup: {self.panel.title}", self.panel.module, self._status()))
        if self.results is not None:
            lines = [f"{text_icon('check' if ok else 'close')} {text}" for _, ok, text in self.results]
            if lines:
                c.add_item(discord.ui.TextDisplay(tree(lines)[:3800]))
            self.add_item(c)
            return
        if self.plan.changes:
            c.add_item(discord.ui.TextDisplay("**Will change**\n" + tree([l.check.text for l in self.plan.changes])))
        if self.plan.correct:
            c.add_item(discord.ui.TextDisplay("**Already correct**\n" + tree([l.check.text for l in self.plan.correct])))
        if self.plan.missing:
            c.add_item(discord.ui.TextDisplay(
                "**Missing permissions**\n" + tree([f"{p.label} in {p.where}" for p in self.plan.missing])))
        if self.plan.errors:
            c.add_item(discord.ui.TextDisplay("**Can't continue**\n" + tree(self.plan.errors)))
        c.add_item(discord.ui.Separator(visible=True))
        c.add_item(nav_row(
            icon_button("Apply", "check", discord.ButtonStyle.primary, self._apply,
                        disabled=self.plan.blocked or not self.plan.changes),
            icon_button("Cancel", "close", discord.ButtonStyle.secondary, self._cancel),
        ))
        self.add_item(c)

    async def _apply(self, interaction: discord.Interaction) -> None:
        if self._busy:
            await interaction.response.defer()
            return
        self._busy = True
        try:
            await interaction.response.defer()
            from utils.module_setup import reach_target_stage

            panel = self.panel
            report: Dict[str, Any] = {}
            # Re-checks first: the server may have changed since the preview was posted.
            ok, summary = await reach_target_stage(panel.bot, panel.guild, panel.module, report=report)
            if "results" not in report:
                self.plan = report.get("plan", self.plan)
                self.build()
                await interaction.edit_original_response(view=self)
                await send_result(interaction, f"Nothing was changed. {summary}", ok=ok)
                return
            self.results = report["results"]
            self.build()
            self.stop()
            await interaction.edit_original_response(view=self)
            await send_result(interaction, summary, ok=ok)
            await panel.rerender_message()
        finally:
            self._busy = False

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.defer()
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.panel.author_id:
            await send_result(interaction, "Only the person who started this setup can apply it.", ok=False)
            return False
        return True
