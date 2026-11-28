"""`/autolog` setup panel, built on utils.modules.panel. The cog is in autolog.py."""

from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from utils.modules.panel import SetupPanel, send_result, settings_grid
from utils.modules.specs.autolog import CATEGORIES, DETECTORS, POST_PERMS, get_any_channel, is_log_channel
from utils.modules.stage import missing_channel_perms
from utils.ui import icon_button, nav_row

_CATEGORY_KEYS = [key for key, _, _ in CATEGORIES]


class AutoLogSetupPanel(SetupPanel):
    module = "autolog"
    title = "AutoLog"
    about = (
        "Dexel posts a card in the log channel for each event you pick: bans, deleted messages, joins and more.",
        "Ban and timeout cards have buttons to undo the action.",
        "Turn single events on or off on the Detectors page.",
        "Dehoist renames are logged in the same channel.",
    )

    # --- helpers ---
    def _on_count(self, keys=DETECTORS) -> int:
        return sum(1 for k in keys if self.cfg.get(k, True))

    def _channel(self) -> Any:
        return get_any_channel(self.guild, self.cfg.get("channel_id"))

    def status(self) -> str:
        cid = self.cfg.get("channel_id")
        if not cid:
            return "**AutoLog is not set up.** Use 1-click setup, or pick a log channel in Settings."
        ch = self._channel()
        if not is_log_channel(ch):
            return "**The log channel is gone.** Use 1-click setup, or pick a new one in Settings."
        missing = missing_channel_perms(self.guild, ch, POST_PERMS)
        if missing:
            return f"**Dexel can't post in <#{cid}>.** Missing: {', '.join(p.label for p in missing)}."
        n, total = self._on_count(), len(DETECTORS)
        if self.cfg.get("enabled"):
            return f"**AutoLog is on.** {n} of {total} events are logged in <#{cid}>."
        return f"**AutoLog is off.** Turn it on to log {n} of {total} events in <#{cid}>."

    # --- pages ---
    def home_buttons(self) -> List[Optional[discord.ui.Item]]:
        return [
            self.page_button("Settings", "settings", "settings",
                             discord.ButtonStyle.primary if self.ready else discord.ButtonStyle.secondary),
            self.gate_button(),
            self.page_button("Detectors", "list", "detectors"),
            self.more_button(),
        ]

    def page_settings(self) -> List[Any]:
        return [
            self.header(self.status(), page="Settings"),
            *settings_grid([
                ("Log channel", self.fmt("channel_id"), None),
                ("Detectors", f"{self._on_count()} of {len(DETECTORS)} on",
                 self.page_button("Open", "list", "detectors")),
            ]),
            discord.ui.Separator(visible=True),
            self.channel_select("channel_id", "Log channel"),
            self.nav_row(),
        ]

    def page_detectors(self) -> List[Any]:
        rows = []
        for key, title, items in CATEGORIES:
            keys = [k for k, _ in items]
            rows.append((title, f"{self._on_count(keys)} of {len(keys)} on",
                         self.page_button("Open", "list", f"det_{key}")))
        all_on = self._on_count() == len(DETECTORS)
        return [
            self.header("Pick which events get a card in the log channel.", page="Detectors"),
            *settings_grid(rows),
            discord.ui.Separator(visible=True),
            nav_row(self._bulk_button(DETECTORS, all_on, "every event")),
            self.nav_row(),
        ]

    def _category_page(self, key: str) -> List[Any]:
        idx = _CATEGORY_KEYS.index(key)
        _, title, items = CATEGORIES[idx]
        keys = [k for k, _ in items]
        prev_key = _CATEGORY_KEYS[idx - 1]
        next_key = _CATEGORY_KEYS[(idx + 1) % len(_CATEGORY_KEYS)]
        return [
            self.header(f"{self._on_count(keys)} of {len(keys)} {title.lower()} events are logged.",
                        page=f"{title} events"),
            *settings_grid([(label, self.fmt(k), self.edit_button(k)) for k, label in items]),
            discord.ui.Separator(visible=True),
            nav_row(self._bulk_button(keys, self._on_count(keys) == len(keys), f"{title.lower()} events"))
            if len(keys) > 1 else None,
            self.nav_row(
                icon_button(None, "prev", callback=self._jump(f"det_{prev_key}")),
                icon_button(None, "next", callback=self._jump(f"det_{next_key}")),
            ),
        ]

    def page_det_moderation(self) -> List[Any]:
        return self._category_page("moderation")

    def page_det_members(self) -> List[Any]:
        return self._category_page("members")

    def page_det_messages(self) -> List[Any]:
        return self._category_page("messages")

    def page_det_server(self) -> List[Any]:
        return self._category_page("server")

    def page_det_voice(self) -> List[Any]:
        return self._category_page("voice")

    # --- controls ---
    def _jump(self, page: str):
        """Prev/Next between category pages: same depth, so the Back target stays the same."""
        async def go(interaction: discord.Interaction) -> None:
            self.page = page
            self.render()
            await self._edit(interaction)
        return go

    def _bulk_button(self, keys, all_on: bool, what: str) -> discord.ui.Button:
        async def flip(interaction: discord.Interaction) -> None:
            value = not all_on
            await self.save(interaction, f"{'Logging' if value else 'Stopped logging'} {what}.",
                            **{k: value for k in keys})
        return icon_button("Turn all off" if all_on else "Turn all on", "power", callback=flip)

    def describe_change(self, key: str) -> str:
        if key in DETECTORS:
            label = self.spec.field(key).label
            return f"{label}: {'logged' if self.cfg.get(key) else 'not logged'}."
        if key == "channel_id" and not self.cfg.get("channel_id"):
            return "Log channel cleared."
        return super().describe_change(key)

    async def after_save(self, interaction: discord.Interaction, values: Dict[str, Any]) -> None:
        channel_id = values.get("channel_id")
        if not channel_id:
            return
        missing = missing_channel_perms(self.guild, get_any_channel(self.guild, channel_id), POST_PERMS)
        if missing:
            await send_result(
                interaction,
                f"Dexel can't post in <#{channel_id}> yet. Missing: {', '.join(p.label for p in missing)}. "
                "1-click setup can fix this.",
                ok=False,
            )


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
