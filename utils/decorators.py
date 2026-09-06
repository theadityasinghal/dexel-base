import time
from functools import wraps
from typing import Callable, Tuple, Dict, Any
import discord
from discord import app_commands


class BotNotInGuild(app_commands.CheckFailure):
    """Raised when a command requires the bot to be installed in the server."""
    def __init__(self, message: str = "This command requires Dexel to be added to this server.") -> None:
        self.message = message
        super().__init__(message)


class DMOnlyCommand(app_commands.CheckFailure):
    """Raised when a command is restricted to Direct Messages only."""
    def __init__(self, message: str = "This command can only be used in Direct Messages (DMs).") -> None:
        self.message = message
        super().__init__(message)


def is_unjoined_guild(interaction: discord.Interaction) -> bool:
    """
    Returns True if the interaction was triggered inside a server where Dexel is NOT a member
    (e.g., triggered via User App installation in an external/unjoined guild).
    """
    if not interaction.guild_id:
        return False
    guild = interaction.guild or (interaction.client.get_guild(interaction.guild_id) if hasattr(interaction, "client") else None)
    if not guild or not getattr(guild, "me", None):
        return True
    return False


def should_be_ephemeral(interaction: discord.Interaction, default: bool = False) -> bool:
    """
    Determines if a command response should be ephemeral.
    Always returns True if the bot is not joined in the current guild (User App context),
    or returns `default` otherwise.
    """
    if default:
        return True
    return is_unjoined_guild(interaction)


def require_bot_in_guild() -> Callable:
    """
    Decorator check requiring the bot to be installed directly in the current guild.
    Restricts allowed contexts to guilds only and allowed installs to guild install only.
    """
    async def predicate(interaction: discord.Interaction) -> bool:
        if not interaction.guild_id:
            raise BotNotInGuild(
                "This command cannot be used in Direct Messages. It requires Dexel to be added to a Discord server."
            )

        guild = interaction.guild or interaction.client.get_guild(interaction.guild_id)
        if not guild or not getattr(guild, "me", None):
            client_guild = interaction.client.get_guild(interaction.guild_id)
            if not client_guild or not getattr(client_guild, "me", None):
                raise BotNotInGuild(
                    "This command requires **Dexel** to be added directly to this server (not just as a user app).\n\n"
                    "If you want to use this bot, add Dexel to your server using the button below."
                )
        return True

    def decorator(target: Any) -> Any:
        try:
            target = app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)(target)
            target = app_commands.allowed_installs(guilds=True, users=False)(target)
        except Exception:
            pass
        return app_commands.check(predicate)(target)

    return decorator


# Alias for convenience
guild_bot_only = require_bot_in_guild


def dm_only() -> Callable:
    """
    Decorator check requiring the command to be executed in Direct Messages (DMs) only.
    Restricts allowed contexts to DMs and private channels, and allowed installs to user install only.
    """
    async def predicate(interaction: discord.Interaction) -> bool:
        if interaction.guild_id is not None:
            raise DMOnlyCommand("This command can only be used in Direct Messages (DMs).")
        return True

    def decorator(target: Any) -> Any:
        try:
            target = app_commands.allowed_contexts(guilds=False, dms=True, private_channels=True)(target)
            target = app_commands.allowed_installs(guilds=False, users=True)(target)
        except Exception:
            pass
        return app_commands.check(predicate)(target)

    return decorator


def unique(timelimit: int = 60) -> Callable:
    """Decorator to deduplicate executions by (guild_id, user_id) within timelimit seconds."""
    cache: Dict[Tuple[int, int], float] = {}

    def decorator(func: Callable) -> Callable:
        @wraps(func)
        async def wrapper(self: Any, message: discord.Message, *args: Any, **kwargs: Any) -> Any:
            if message.author.bot or not message.guild:
                return

            key = (message.guild.id, message.author.id)
            now = time.monotonic()

            if now - cache.get(key, 0.0) < timelimit:
                return  # standard cooldown / deduplication

            cache[key] = now
            return await func(self, message, *args, **kwargs)

        return wrapper

    return decorator
