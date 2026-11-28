import time
from functools import wraps
from typing import Callable, Tuple, Dict, Any
import discord
from discord import app_commands
from config import config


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
    (e.g., triggered via User App installation in an external/unjoined guild) or the guild is unavailable.
    """
    if not interaction.guild_id:
        return False

    client = getattr(interaction, "client", None)
    if client:
        cached_guild = client.get_guild(interaction.guild_id)
        if cached_guild and not getattr(cached_guild, "unavailable", False):
            return False

    guild = interaction.guild
    if guild:
        if getattr(guild, "unavailable", False) or not getattr(guild, "name", "").strip():
            return True
        me = getattr(guild, "me", None)
        # Check that me is a genuine cached member (joined_at is present for real guild members)
        if me and getattr(me, "joined_at", None) is not None:
            return False

    return True


def should_be_ephemeral(interaction: discord.Interaction, default: bool = False) -> bool:
    """
    Determines if a command response should be ephemeral.
    Always returns True if the bot is not joined in the current guild (User App context),
    or returns `default` otherwise.
    """
    if default:
        return True
    return is_unjoined_guild(interaction)


class EphemeralResponseProxy:
    """Wraps discord.InteractionResponse to enforce ephemeral=True on responses."""

    def __init__(self, original: Any) -> None:
        self._original = original

    def __getattr__(self, name: str) -> Any:
        return getattr(self._original, name)

    async def send_message(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["ephemeral"] = True
        return await self._original.send_message(*args, **kwargs)

    async def defer(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["ephemeral"] = True
        return await self._original.defer(*args, **kwargs)

    def __repr__(self) -> str:
        return f"<EphemeralResponseProxy({self._original!r})>"


class EphemeralFollowupProxy:
    """Wraps discord.Webhook (interaction.followup) to enforce ephemeral=True on followups."""

    def __init__(self, original: Any) -> None:
        self._original = original

    def __getattr__(self, name: str) -> Any:
        return getattr(self._original, name)

    async def send(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["ephemeral"] = True
        return await self._original.send(*args, **kwargs)

    def __repr__(self) -> str:
        return f"<EphemeralFollowupProxy({self._original!r})>"


def make_interaction_ephemeral(interaction: discord.Interaction) -> None:
    """
    Wraps interaction.response and interaction.followup to ensure all responses
    sent via send_message, defer, or followup.send are forced to be ephemeral.
    """
    try:
        curr_resp = getattr(interaction, "_cs_response", None)
        if not isinstance(curr_resp, EphemeralResponseProxy):
            orig_resp = curr_resp or interaction.response
            interaction._cs_response = EphemeralResponseProxy(orig_resp)
    except Exception:
        pass

    try:
        curr_followup = getattr(interaction, "_cs_followup", None)
        if not isinstance(curr_followup, EphemeralFollowupProxy):
            orig_followup = curr_followup or interaction.followup
            interaction._cs_followup = EphemeralFollowupProxy(orig_followup)
    except Exception:
        pass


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

        if is_unjoined_guild(interaction):
            raise BotNotInGuild(
                "This command requires **Dexel** to be added directly to this server (not just as a user app).\n\n"
                "If you want to use this bot, add Dexel to your server using the button below."
            )
        return True

    def decorator(target: Any) -> Any:
        try:
            target = app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)(target)
            target = app_commands.allowed_installs(guilds=True, users=True)(target)
        except Exception:
            pass
        return app_commands.check(predicate)(target)

    return decorator


# Alias for convenience
guild_bot_only = require_bot_in_guild


def dm_only() -> Callable:
    """
    Decorator check requiring the command to be executed in Direct Messages (DMs) only.
    Allows all contexts and installs so command is discoverable everywhere, with runtime DM check.
    """
    async def predicate(interaction: discord.Interaction) -> bool:
        if interaction.guild_id is not None:
            raise DMOnlyCommand("This command can only be used in Direct Messages (DMs).")
        return True

    def decorator(target: Any) -> Any:
        try:
            target = app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)(target)
            target = app_commands.allowed_installs(guilds=True, users=True)(target)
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
