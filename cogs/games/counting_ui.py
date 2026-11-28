"""`/counting setup` panel, built on utils.modules.panel.

Config (the channel) goes through the counting spec; the game state (count, high score, last counter)
is read with ``get_counting_state`` and changed with the game methods (``set_count_manually``, the
cog's ``reset_game``).
"""

from typing import Any, Dict, List

import discord
from discord.ext import commands

from utils.modules.panel import SetupPanel, _get_db, send_result, settings_grid
from utils.modules.specs.counting import COUNT_PERMS
from utils.modules.stage import missing_channel_perms
from utils.ui import ModernModal, confirm_in_place, icon_button

MAX_COUNT = 1_000_000_000


async def _load(bot: Any, guild_id: int) -> Dict[str, Any]:
    from cogs.games.counting import load_counting

    return await load_counting(_get_db(bot), guild_id)


class SetCountModal(ModernModal):
    def __init__(self, panel: "CountingSetupPanel"):
        super().__init__(title="Set the count")
        self.panel = panel
        self.input = discord.ui.TextInput(
            label="Current count",
            placeholder=f"0 to {MAX_COUNT:,}. The next number is one more.",
            default=str(panel.cfg.get("current_count") or 0),
            min_length=1,
            max_length=10,
        )
        self.add_item(self.input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            value = int(self.input.value.strip().replace(",", ""))
            if not 0 <= value <= MAX_COUNT:
                raise ValueError
        except ValueError:
            await send_result(interaction, f"Enter a whole number from 0 to {MAX_COUNT:,}.", ok=False)
            return
        await self.panel.set_count(interaction, value)


class CountingSetupPanel(SetupPanel):
    module = "counting"
    title = "Counting"
    about = (
        "Members count up one number at a time in the counting channel: 1, 2, 3 and so on.",
        "Dexel reacts to every number: a check when it's right, a cross when it's wrong.",
        "A wrong number, or one person counting twice in a row, sends the count back to 0.",
        "Simple math like `5*2` counts too, and the high score is always kept.",
        "`/counting stats` shows the current count and the high score.",
    )

    @classmethod
    async def open(cls, interaction: discord.Interaction, bot: Any) -> "CountingSetupPanel":
        cfg = await _load(bot, interaction.guild.id)
        panel = cls(bot, interaction.user.id, interaction.guild, cfg)
        await interaction.response.send_message(view=panel)
        try:
            panel.message = await interaction.original_response()
        except discord.HTTPException:
            pass
        return panel

    async def reload(self) -> None:
        self.cfg = await _load(self.bot, self.guild.id)

    # --- text ---
    def _missing(self) -> list:
        cid = self.cfg.get("channel_id")
        return missing_channel_perms(self.guild, self.guild.get_channel(int(cid)), COUNT_PERMS) if cid else []

    def status(self) -> str:
        c = self.cfg
        channel = c.get("channel_id")
        next_num = int(c.get("current_count") or 0) + 1
        if not channel:
            return "**Counting is not set up.** Use 1-click setup, or pick a channel in Settings."
        missing = self._missing()
        if missing:
            return f"**Dexel can't count in <#{channel}>.** Missing: {', '.join(p.label for p in missing)}."
        if c.get("enabled"):
            return f"**Counting is on in <#{channel}>.** The next number is {next_num}."
        return f"**Counting is off.** Turn it on to keep counting in <#{channel}> from {next_num}."

    # --- pages ---
    def home_buttons(self) -> List[Any]:
        return [
            self.page_button("Settings", "settings", "settings",
                             discord.ButtonStyle.secondary if not self.ready else discord.ButtonStyle.primary),
            self.gate_button(),
            self.page_button("Game", "trophy", "game"),
            self.more_button(),
        ]

    def page_settings(self) -> List[Any]:
        return [
            self.header(self.status(), page="Settings"),
            *settings_grid([
                ("Channel", self.fmt("channel_id"), None),
            ]),
            discord.ui.Separator(visible=True),
            self.channel_select("channel_id", "Counting channel (switching keeps the count)"),
            self.nav_row(),
        ]

    def page_game(self) -> List[Any]:
        c = self.cfg
        count = int(c.get("current_count") or 0)
        last = c.get("last_user_id")
        has_channel = bool(c.get("channel_id"))
        set_btn = icon_button("Set", "edit", callback=self._open_set_count, disabled=not has_channel)
        return [
            self.header(f"**The count is {count}.** The next number is {count + 1}.", page="Game"),
            *settings_grid([
                ("Current count", str(count), set_btn),
                ("High score", str(int(c.get("high_score") or 0)), None),
                ("Last counter", f"<@{last}>" if last else "Nobody yet", None),
            ]),
            discord.ui.Separator(visible=True),
            self.nav_row(icon_button("Reset to 0", "reset", discord.ButtonStyle.danger, self._reset_count,
                                     disabled=not has_channel or count == 0)),
        ]

    # --- results ---
    def describe_change(self, key: str) -> str:
        if key == "channel_id":
            cid = self.cfg.get("channel_id")
            return f"Counting channel set to <#{cid}>." if cid else "Counting channel cleared."
        return super().describe_change(key)

    async def after_save(self, interaction: discord.Interaction, values: Dict[str, Any]) -> None:
        if values.get("channel_id") and self._missing():
            await send_result(
                interaction,
                f"Dexel can't count in <#{values['channel_id']}> yet. Missing: "
                f"{', '.join(p.label for p in self._missing())}. 1-click setup can fix this.",
                ok=False,
            )

    # --- game actions ---
    def _invalidate_game(self) -> None:
        cog = self.bot.get_cog("counting")
        if cog is not None and hasattr(cog, "invalidate_config_cache"):
            cog.invalidate_config_cache(self.guild.id)

    async def _open_set_count(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(SetCountModal(self))

    async def set_count(self, interaction: discord.Interaction, value: int) -> None:
        if self._busy:
            await interaction.response.defer()
            return
        self._busy = True
        try:
            await self.db.set_count_manually(self.guild.id, value)
            self._invalidate_game()
            await self.done(interaction, f"The count is now {value}. The next number is {value + 1}.")
        finally:
            self._busy = False

    async def _reset_count(self, interaction: discord.Interaction) -> None:
        if self._busy:
            await interaction.response.defer()
            return
        confirmed = await confirm_in_place(
            interaction,
            f"The count goes back to 0 (it is **{int(self.cfg.get('current_count') or 0)}** now). "
            "The high score is kept.",
            confirm_label="Reset to 0",
        )
        if not confirmed:
            self.render()
            await interaction.edit_original_response(view=self)
            return
        self._busy = True
        try:
            cog = self.bot.get_cog("counting")
            if cog is None:
                ok, msg = False, "Counting isn't loaded right now. Try again in a moment."
            else:
                ok, msg, _ = await cog.reset_game(self.guild.id)
            await self.done(interaction, msg, ok)
        finally:
            self._busy = False


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
