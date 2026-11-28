import logging
import traceback
import discord
from discord import app_commands
from utils.decorators import BotNotInGuild, DMOnlyCommand, is_unjoined_guild
from utils.permissions import PermissionDenied
from utils.ai_errors import AIUnavailableError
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


# CheckFailures that have their own message: never answered with "Server Installation Required".
_NOT_INSTALL_ERRORS = (app_commands.CommandOnCooldown, GlobalRateLimited, AIRateLimited, PermissionDenied)


def format_perms(perms: list[str]) -> str:
    """Format permission names into human-readable strings."""
    return ", ".join(p.replace("_", " ").title() for p in perms)


def setup_error_handler(bot: discord.Client) -> None:
    """Attach the global app command error handler to the bot's command tree."""
    @bot.tree.error
    async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        # Autocomplete interactions cannot receive messages/embeds and should not log to error channels
        if interaction.type is discord.InteractionType.autocomplete:
            if not interaction.response.is_done():
                try:
                    await interaction.response.autocomplete([])
                except Exception:
                    pass
            return


        # Unwrap command execution errors if needed
        if isinstance(error, app_commands.CommandInvokeError):
            error = error.original  # type: ignore

        title = "Error"
        view: discord.ui.View | None = None
        color = COLOR_DEFAULT

        # Check if the error is due to DM context or user-installed app context without bot membership
        is_dm = not interaction.guild_id
        is_unjoined = is_unjoined_guild(interaction)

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
                f"🤖 Dexel AI is currently handling heavy bot-wide load (30 requests/min limit reached).\n\n"
                f"Please wait **{error.retry_after:.1f}s** before trying again."
            )
            color = COLOR_DEFAULT
        elif isinstance(error, GlobalRateLimited):
            is_rate_limit_error = True
            title = "Too Many Requests"
            msg = f"⏳ You are sending commands too quickly. Slow down and try again in **{error.retry_after:.1f}s**."
            color = COLOR_DEFAULT
        elif isinstance(error, DMOnlyCommand):
            title = "Direct Messages Only"
            msg = "⛔ This command can only be used in Direct Messages (DMs)."
            color = COLOR_DEFAULT
        elif isinstance(error, BotNotInGuild):
            title = "Server Installation Required"
            if is_dm:
                msg = "This command cannot be used in Direct Messages. It requires Dexel to be added to a Discord server."
            else:
                msg = (
                    "This command requires **Dexel** to be added directly to this server (not just as a user app).\n\n"
                    "If you want to use this bot, add Dexel to your server using the button below."
                )
            view = ServerInstallationPromptView(title=title, description=msg)
        elif isinstance(error, app_commands.NoPrivateMessage) or (is_dm and isinstance(error, (app_commands.MissingPermissions, app_commands.BotMissingPermissions, app_commands.CheckFailure)) and not isinstance(error, _NOT_INSTALL_ERRORS)):
            title = "Server Installation Required"
            msg = "This command cannot be used in Direct Messages. It requires Dexel to be added to a Discord server."
            view = ServerInstallationPromptView(title=title, description=msg)
        elif is_unjoined and isinstance(error, (app_commands.MissingPermissions, app_commands.BotMissingPermissions, app_commands.CheckFailure)) and not isinstance(error, _NOT_INSTALL_ERRORS):
            title = "Server Installation Required"
            msg = (
                "This command requires **Dexel** to be added directly to this server (not just as a user app).\n\n"
                "If you want to use this bot, add Dexel to your server using the button below."
            )
            view = ServerInstallationPromptView(title=title, description=msg)
        elif isinstance(error, PermissionDenied):
            title = "Missing Permissions"
            msg = str(error)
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
        elif isinstance(error, discord.Forbidden):
            title = "Permission Denied"
            msg = (
                "⛔ I don't have the required Discord permissions to perform this action.\n\n"
                "Please verify my role hierarchy and channel permissions in your server settings."
            )
        elif isinstance(error, discord.NotFound):
            title = "Target Not Found"
            msg = "🔍 The requested Discord resource (message, channel, role, or user) was not found or was deleted."
        elif isinstance(error, app_commands.TransformerError):
            title = "Invalid Parameter"
            msg = f"⚠️ Could not parse parameter: {error}"
        elif isinstance(error, app_commands.CheckFailure):
            msg = "You can't use this command right now."
        elif isinstance(error, AIUnavailableError):
            from utils.ai_error_ui import build_error_view

            msg = ""
            view = build_error_view(error.kind, key=(interaction.channel_id, interaction.user.id))
        else:
            cmd_name = ErrorLogger._extract_command_name(interaction=interaction, error=error) or getattr(interaction.command, "qualified_name", getattr(interaction.command, "name", "unknown"))
            logger.error(f"Unhandled error in command '/{cmd_name}': {error}", exc_info=error)
            print(f"[Error Handler] Unhandled error in command '/{cmd_name}': {error}")
            msg = "An unexpected error occurred while executing this command."

        embed = discord.Embed(title=title, description=msg, color=color)

        try:
            if view is not None and getattr(view, "has_components_v2", lambda: False)():
                # Components V2 views cannot be combined with embeds (Discord HTTP 400 error code 50035)
                if interaction.response.is_done():
                    try:
                        await interaction.edit_original_response(view=view)
                    except Exception:
                        await interaction.followup.send(view=view, ephemeral=True)
                else:
                    await interaction.response.send_message(view=view, ephemeral=True)
            else:
                send_kwargs = {"embed": embed, "ephemeral": True}
                if view is not None:
                    send_kwargs["view"] = view

                if interaction.response.is_done():
                    try:
                        await interaction.edit_original_response(embed=embed, view=view or discord.utils.MISSING)
                    except Exception:
                        await interaction.followup.send(**send_kwargs)
                else:
                    await interaction.response.send_message(**send_kwargs)
        except discord.HTTPException as http_err:
            logger.warning(f"[Error Handler] Failed to dispatch error response: {http_err}")

        # Distinguish between normal user check restrictions and unexpected runtime exceptions
        is_check_restriction = isinstance(
            error,
            (
                app_commands.CheckFailure,
                app_commands.CommandOnCooldown,
                app_commands.CommandNotFound,
                discord.Forbidden,
                discord.NotFound,
                discord.InteractionResponded,
                app_commands.TransformerError,
            ),
        )

        # Forward rate limit errors and unhandled exceptions to the designated error channel
        try:
            if is_rate_limit_error:
                await ErrorLogger.log_error(bot, error, interaction=interaction, is_rate_limit=True)
            elif not is_check_restriction:
                await ErrorLogger.log_error(bot, error, interaction=interaction)
        except Exception:
            pass

        # Log command execution attempt in response logger
        try:
            await ResponseLogger.log_command(
                bot,
                interaction,
                command=getattr(interaction, "command", None),
                error=error,
                is_blocked=is_check_restriction,
            )
        except Exception:
            pass
