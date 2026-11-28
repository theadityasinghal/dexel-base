"""`/starboard setup` panel, built on utils.modules.panel (the reference for module setup panels)."""

from typing import Any, Dict, List

import discord
from discord.ext import commands

from utils.modules.panel import SetupPanel, send_result, settings_grid
from utils.modules.stage import missing_channel_perms
from utils.modules.specs.starboard import POST_PERMS


class StarboardSetupPanel(SetupPanel):
    module = "starboard"
    title = "Starboard"
    about = (
        "Members react to a message with the star emoji.",
        "Once it gets enough stars, Dexel reposts it in the starboard channel with a link back.",
        "The post keeps its star count up to date as more people react.",
        "`/starboard leaderboard` shows the most starred members and posts.",
    )

    def status(self) -> str:
        c = self.cfg
        channel, threshold, emoji = c.get("channel_id"), c.get("threshold", 3), c.get("star_emoji", "⭐")
        if not channel:
            return "**Starboard is not set up.** Use 1-click setup, or pick a channel in Settings."
        missing = missing_channel_perms(self.guild, self.guild.get_channel(int(channel)), POST_PERMS)
        if missing:
            return f"**Dexel can't post in <#{channel}>.** Missing: {', '.join(p.label for p in missing)}."
        if c.get("enabled"):
            return f"**Starboard is on.** Messages with {threshold} {emoji} are posted in <#{channel}>."
        return f"**Starboard is off.** Turn it on to post messages with {threshold} {emoji} in <#{channel}>."

    def page_settings(self) -> List[Any]:
        return [
            self.header(self.status(), page="Settings"),
            *settings_grid([
                ("Channel", self.fmt("channel_id"), None),
                ("Star emoji", self.fmt("star_emoji"), self.edit_button("star_emoji")),
                ("Stars needed", self.fmt("threshold"), self.edit_button("threshold")),
                ("Self-stars count", self.fmt("allow_self_star"), self.edit_button("allow_self_star")),
                ("Bot messages can be starred", self.fmt("allow_bots"), self.edit_button("allow_bots")),
                ("Ignored channels", self.fmt("ignore_channels"), None),
            ]),
            discord.ui.Separator(visible=True),
            self.channel_select("channel_id", "Starboard channel"),
            self.channel_select(
                "ignore_channels", "Ignored channels (never starred, up to 10)",
                (discord.ChannelType.text, discord.ChannelType.voice, discord.ChannelType.forum),
            ),
            self.nav_row(),
        ]

    def describe_change(self, key: str) -> str:
        if key == "ignore_channels":
            n = len(self.cfg.get("ignore_channels") or [])
            return f"Ignoring {n} channel{'s' if n != 1 else ''}." if n else "No channels are ignored."
        if key == "channel_id" and not self.cfg.get("channel_id"):
            return "Starboard channel cleared."
        return super().describe_change(key)

    async def after_save(self, interaction: discord.Interaction, values: Dict[str, Any]) -> None:
        channel_id = values.get("channel_id")
        if not channel_id:
            return
        missing = missing_channel_perms(self.guild, self.guild.get_channel(int(channel_id)), POST_PERMS)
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
