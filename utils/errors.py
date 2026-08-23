import logging
import discord
from discord import app_commands

import hyperparams
from utils.decorators import BotNotInGuild
from utils.rate_limiter import (
    GlobalRateLimited,
    AIRateLimited,
    UserBlacklisted,
    GuildBlacklisted,
)
from utils.error_logger import ErrorLogger
from utils.response_logger import ResponseLogger
from utils.ui import ServerInstallationPromptView, COLOR_DEFAULT

logger = logging.getLogger("dexel.errors")


def format_perms(perms: list[str]) -> str:
    """Format permission names into human-readable strings."""
    return ", ".join(p.replace("_", " ").title() for p in perms)


def setup_error_handler(bot: discord.Client) -> None:
    """Attach the global app command error handler to the bot's command tree."""
    @bot.tree.error
    async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        # Unwrap command execution errors if needed
        if isinstance(error, app_commands.CommandInvokeError):
            error = error.original  # type: ignore

        title = "Error"
        view: discord.ui.View | None = None
        color = COLOR_DEFAULT

        # Check if the error is due to DM context or user-installed app context without bot membership
        is_dm = not interaction.guild_id
        is_unjoined_guild = False
        if not is_dm and interaction.guild_id:
            guild = interaction.guild or bot.get_guild(interaction.guild_id)
            if not guild or not getattr(guild, "me", None):
                client_guild = bot.get_guild(interaction.guild_id)
                if not client_guild or not getattr(client_guild, "me", None):
                    is_unjoined_guild = True

        is_rate_limit_error = False

        if isinstance(error, UserBlacklisted):
            title = "Access Restricted"
            msg = (
                f"⛔ You have been blacklisted from using **Dexel**.\n\n"
                f"**Reason**: `{error.reason}`\n\n"
                f"*If you believe this is an error, appeal via our support server.*"
            )
            color = COLOR_DEFAULT
        elif isinstance(error, GuildBlacklisted):
            title = "Server Restricted"
            msg = (
                f"⛔ This server has been blacklisted from using **Dexel**.\n\n"
                f"**Reason**: `{error.reason}`\n\n"
                f"*If you believe this is an error, contact support via our official server.*"
            )
            color = COLOR_DEFAULT
        elif isinstance(error, AIRateLimited):
            is_rate_limit_error = True
            title = "AI Global Traffic Limit"
            msg = (
                f"🤖 Dexel AI is currently handling heavy bot-wide load "
                f"({hyperparams.AI_REQUESTS_PER_MINUTE} requests/min limit reached).\n\n"
                f"Please wait **{error.retry_after:.1f}s** before trying again."
            )
            color = COLOR_DEFAULT
        elif isinstance(error, GlobalRateLimited):
            is_rate_limit_error = True
            title = "Too Many Requests"
            msg = f"⏳ You are sending commands too quickly. Slow down and try again in **{error.retry_after:.1f}s**."
            color = COLOR_DEFAULT
        elif isinstance(error, BotNotInGuild):
            title = "Server Installation Required"
            msg = str(error)
            view = ServerInstallationPromptView()
        elif isinstance(error, app_commands.NoPrivateMessage) or (is_dm and isinstance(error, (app_commands.MissingPermissions, app_commands.BotMissingPermissions, app_commands.CheckFailure))):
            title = "Server Installation Required"
            msg = "This command cannot be used in Direct Messages. It requires Dexel to be added to a Discord server."
            view = ServerInstallationPromptView()
        elif is_unjoined_guild and isinstance(error, (app_commands.MissingPermissions, app_commands.BotMissingPermissions, app_commands.CheckFailure)):
            title = "Server Installation Required"
            msg = (
                "This command requires **Dexel** to be added directly to this server (not just as a user app).\n\n"
                "Dexel needs server permissions to manage channels, roles, moderation, and server features."
            )
            view = ServerInstallationPromptView()
        elif isinstance(error, app_commands.MissingPermissions):
            title = "Missing Permissions"
            perms = format_perms(error.missing_permissions)
            msg = f"You need the **{perms}** permission(s) to use this command."
        elif isinstance(error, app_commands.BotMissingPermissions):
            title = "Bot Missing Permissions"
            perms = format_perms(error.missing_permissions)
            msg = f"I'm missing the **{perms}** permission(s) needed to run this command."
        elif isinstance(error, app_commands.CommandOnCooldown):
            is_rate_limit_error = True
            title = "Command on Cooldown"
            msg = f"⏳ Slow down — try again in **{error.retry_after:.1f}s**."
            color = COLOR_DEFAULT
        elif isinstance(error, app_commands.CommandNotFound):
            title = "Command Not Found"
            cmd_name = getattr(error, "name", "that command")
            msg = f"The command `/{cmd_name}` was not found. Use `/help` to see all available commands."
        elif isinstance(error, app_commands.CheckFailure):
            msg = "You can't use this command right now."
        else:
            cmd_name = getattr(interaction.command, "qualified_name", getattr(interaction.command, "name", "unknown"))
            logger.error(f"Unhandled error in command '/{cmd_name}': {error}", exc_info=error)
            print(f"[Error Handler] Unhandled error in command '/{cmd_name}': {error}")
            msg = "An unexpected error occurred while executing this command."

        embed = discord.Embed(title=title, description=msg, color=color)

        try:
            send_kwargs = {"embed": embed, "ephemeral": True}
            if view is not None:
                send_kwargs["view"] = view

            if interaction.response.is_done():
                await interaction.followup.send(**send_kwargs)
            else:
                await interaction.response.send_message(**send_kwargs)
        except discord.HTTPException:
            pass

        # Forward rate limit errors and unhandled exceptions to the designated error channel
        try:
            if is_rate_limit_error:
                await ErrorLogger.log_error(bot, error, interaction=interaction, is_rate_limit=True)
            elif not isinstance(error, (
                app_commands.MissingPermissions,
                app_commands.BotMissingPermissions,
                app_commands.NoPrivateMessage,
                BotNotInGuild,
                UserBlacklisted,
                GuildBlacklisted,
                app_commands.CommandNotFound,
                app_commands.CheckFailure,
            )):
                await ErrorLogger.log_error(bot, error, interaction=interaction)
        except Exception:
            pass

        # Log command execution attempt in response logger
        try:
            await ResponseLogger.log_command(bot, interaction, command=getattr(interaction, "command", None), error=error)
        except Exception:
            pass
