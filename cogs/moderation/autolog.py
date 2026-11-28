"""`/autolog`: opens the AutoLog setup panel. The event listeners live in autolog_events.py."""

from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.moderation.autolog_ui import AutoLogSetupPanel
from utils.decorators import require_bot_in_guild
from utils.modules.panel import send_result
from utils.permissions import require_perm


class AutoLog(commands.Cog):
    """The /autolog setup panel."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    @app_commands.command(name="autolog", description="Set up the log channel and pick which server events get logged")
    @require_perm("autolog", "autolog")
    @require_bot_in_guild()
    async def autolog(self, interaction: discord.Interaction) -> None:
        """Open the AutoLog setup panel (public; results are sent ephemerally)."""
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await send_result(interaction, "Run this in a server.", ok=False)
            return
        if not await self._get_db():
            await send_result(interaction, "The database is unavailable right now. Try again in a moment.", ok=False)
            return
        await AutoLogSetupPanel.open(interaction, self.bot)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AutoLog(bot))
