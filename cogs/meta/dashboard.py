import discord
from discord import app_commands
from discord.ext import commands

from cogs.meta.dashboard_ui import DashboardState, build_page
from utils.decorators import require_bot_in_guild
from utils.onboarding import build_dashboard_denied_view
from utils.permissions import check as perm_check
from utils.rate_limiter import command_cooldown


class Dashboard(commands.Cog):
    """Admin hub for setting up and managing Dexel in a server."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="dashboard", description="Set up and manage Dexel in this server")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def dashboard(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Run this inside a server.", ephemeral=True)
            return
        if not perm_check(interaction.user, "core", "commands", "dashboard")[0]:
            await interaction.response.send_message(view=build_dashboard_denied_view(), ephemeral=True)
            return
        await interaction.response.defer()
        panel, _ = await build_page(DashboardState(self.bot, interaction.guild, interaction.user.id))
        panel.message = await interaction.followup.send(view=panel, wait=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Dashboard(bot))
