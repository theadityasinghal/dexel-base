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


def require_bot_in_guild() -> Callable:
    """Decorator check requiring the bot to be installed in the current guild."""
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
                    "Dexel needs server permissions to manage channels, roles, moderation, and server features."
                )
        return True

    return app_commands.check(predicate)


# Alias for convenience
guild_bot_only = require_bot_in_guild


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
