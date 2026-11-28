from __future__ import annotations

import time
import logging
from typing import Optional, Callable, Dict, List, Any
import discord
from discord import app_commands

from config import config
import hyperparams

logger = logging.getLogger("dexel.rate_limiter")


class GlobalRateLimited(app_commands.CheckFailure):
    """Raised when a user or guild exceeds the bot-level global interaction rate limit."""
    def __init__(self, retry_after: float, scope: str = "user") -> None:
        self.retry_after = max(0.1, retry_after)
        self.scope = scope
        super().__init__(f"Global rate limit reached for {scope}. Retry after {self.retry_after:.1f}s.")


class AIRateLimited(app_commands.CheckFailure):
    """Raised when the bot-wide AI request quota (hyperparams.AI_REQUESTS_PER_MINUTE) is reached."""
    def __init__(self, retry_after: float) -> None:
        self.retry_after = max(0.1, retry_after)
        super().__init__(
            f"Global AI rate limit reached ({hyperparams.AI_REQUESTS_PER_MINUTE} req/min). "
            f"Retry after {self.retry_after:.1f}s."
        )


class UserBlacklisted(app_commands.CheckFailure):
    """Raised when a blacklisted user attempts to interact with the bot."""
    def __init__(self, reason: str = "Violation of bot rules / abuse") -> None:
        self.reason = reason
        super().__init__(f"User is blacklisted: {reason}")


class GuildBlacklisted(app_commands.CheckFailure):
    """Raised when a command is executed in a blacklisted server."""
    def __init__(self, reason: str = "Violation of bot rules / abuse") -> None:
        self.reason = reason
        super().__init__(f"Guild is blacklisted: {reason}")


class GlobalRateLimiter:
    """
    Centralized rate limiter, global AI concurrency tracker, blacklist cache, and legal agreements cache.
    """
    _instance: Optional[GlobalRateLimiter] = None

    def __init__(self, bot: discord.Client) -> None:
        self.bot = bot
        self.user_burst_limit = hyperparams.USER_COMMANDS_PER_WINDOW
        self.user_window_seconds = hyperparams.USER_WINDOW_SECONDS
        self.guild_burst_limit = hyperparams.GUILD_COMMANDS_PER_WINDOW
        self.guild_window_seconds = hyperparams.GUILD_WINDOW_SECONDS

        # Bot-wide AI requests per minute
        self.ai_global_limit = hyperparams.AI_REQUESTS_PER_MINUTE
        self.ai_global_window = 60.0
        self._ai_timestamps: List[float] = []

        # Sliding window timestamps
        self._user_timestamps: Dict[int, List[float]] = {}
        self._guild_timestamps: Dict[int, List[float]] = {}
        self._last_prune: float = 0.0

        # In-memory blacklist cache: target_id -> reason
        self.blacklisted_users: Dict[int, str] = {}
        self.blacklisted_guilds: Dict[int, str] = {}

        # In-memory legal agreements cache: set of user_id

        GlobalRateLimiter._instance = self

    def _prune_stale_keys(self, now: float) -> None:
        """Prune inactive user and guild timestamp lists to prevent unbounded memory growth."""
        if now - self._last_prune < 30.0:
            return
        self._last_prune = now

        u_cutoff = now - self.user_window_seconds
        stale_users = [uid for uid, times in self._user_timestamps.items() if not times or times[-1] <= u_cutoff]
        for uid in stale_users:
            self._user_timestamps.pop(uid, None)

        g_cutoff = now - self.guild_window_seconds
        stale_guilds = [gid for gid, times in self._guild_timestamps.items() if not times or times[-1] <= g_cutoff]
        for gid in stale_guilds:
            self._guild_timestamps.pop(gid, None)

        ai_cutoff = now - self.ai_global_window
        self._ai_timestamps = [t for t in self._ai_timestamps if t > ai_cutoff]


    @classmethod
    def get_instance(cls) -> Optional[GlobalRateLimiter]:
        return cls._instance

    async def load_blacklists(self) -> None:
        """Load all blacklisted users and guilds into fast in-memory sets from the database."""
        db = getattr(self.bot, "db_manager", None)
        if not db:
            return

        try:
            records = await db.load_all_blacklists()
            self.blacklisted_users.clear()
            self.blacklisted_guilds.clear()

            for row in records:
                target_id = int(row["target_id"])
                target_type = row["target_type"].lower()
                reason = row.get("reason") or "Violation of bot rules / abuse"

                if target_type == "user":
                    self.blacklisted_users[target_id] = reason
                elif target_type == "guild":
                    self.blacklisted_guilds[target_id] = reason

            logger.info(
                f"Loaded {len(self.blacklisted_users)} blacklisted user(s) "
                f"and {len(self.blacklisted_guilds)} blacklisted guild(s) into memory."
            )
        except Exception as e:
            logger.error(f"Failed to load blacklists from database: {e}", exc_info=True)

    async def add_blacklist(self, target_id: int, target_type: str, reason: str, created_by: int) -> None:
        """Add a target to database and in-memory cache."""
        target_type = target_type.lower()
        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_blacklist(target_id, target_type, reason, created_by)

        if target_type == "user":
            self.blacklisted_users[target_id] = reason
        elif target_type == "guild":
            self.blacklisted_guilds[target_id] = reason

    async def remove_blacklist(self, target_id: int, target_type: str) -> bool:
        """Remove a target from database and in-memory cache."""
        target_type = target_type.lower()
        db = getattr(self.bot, "db_manager", None)
        removed = False
        if db:
            removed = await db.remove_blacklist(target_id, target_type)

        if target_type == "user":
            self.blacklisted_users.pop(target_id, None)
        elif target_type == "guild":
            self.blacklisted_guilds.pop(target_id, None)
        return removed

    def check_interaction(self, interaction: discord.Interaction) -> bool:
        """
        Global interaction check running before ANY command or view execution.
        Validates:
        2. Owner exemption (for blacklists and rate limits)
        3. User blacklist
        4. Guild blacklist
        5. User sliding window rate limit (5 / 10s)
        6. Guild sliding window rate limit (25 / 10s)
        """
        user_id = interaction.user.id

        # 1. Bot Owner bypasses all ToS prompts, blacklists, and rate limits
        if user_id == config.OWNER_ID:
            return True

        # 3. Check User Blacklist
        if user_id in self.blacklisted_users:
            raise UserBlacklisted(self.blacklisted_users[user_id])

        # 4. Check Guild Blacklist
        guild_id = interaction.guild_id
        if guild_id and guild_id in self.blacklisted_guilds:
            raise GuildBlacklisted(self.blacklisted_guilds[guild_id])

        # Autocomplete events bypass command execution rate limits (each keystroke is an autocomplete event)
        if interaction.type is discord.InteractionType.autocomplete:
            return True

        now = time.monotonic()
        self._prune_stale_keys(now)

        # 5. User Sliding Window (5 commands / 10 seconds)
        u_times = self._user_timestamps.setdefault(user_id, [])
        # Prune old timestamps
        u_cutoff = now - self.user_window_seconds
        self._user_timestamps[user_id] = [t for t in u_times if t > u_cutoff]
        u_times = self._user_timestamps[user_id]

        if len(u_times) >= self.user_burst_limit:
            oldest = u_times[0]
            retry_after = (oldest + self.user_window_seconds) - now
            raise GlobalRateLimited(retry_after=retry_after, scope="user")

        # 6. Guild Sliding Window (25 commands / 10 seconds)
        if guild_id:
            g_times = self._guild_timestamps.setdefault(guild_id, [])
            g_cutoff = now - self.guild_window_seconds
            self._guild_timestamps[guild_id] = [t for t in g_times if t > g_cutoff]
            g_times = self._guild_timestamps[guild_id]

            if len(g_times) >= self.guild_burst_limit:
                oldest = g_times[0]
                retry_after = (oldest + self.guild_window_seconds) - now
                raise GlobalRateLimited(retry_after=retry_after, scope="server")

        # Record this execution
        self._user_timestamps[user_id].append(now)
        if guild_id:
            self._guild_timestamps[guild_id].append(now)

        return True

    def check_ai_global_rate_limit(self, user_id: int) -> bool:
        """
        Checks and updates the bot-wide AI sliding window (30 requests / 60 seconds).
        Owner is exempt.
        """
        if user_id == config.OWNER_ID:
            return True

        now = time.monotonic()
        cutoff = now - self.ai_global_window
        self._ai_timestamps = [t for t in self._ai_timestamps if t > cutoff]

        if len(self._ai_timestamps) >= self.ai_global_limit:
            oldest = self._ai_timestamps[0]
            retry_after = (oldest + self.ai_global_window) - now
            raise AIRateLimited(retry_after=retry_after)

        self._ai_timestamps.append(now)
        return True

def command_cooldown(rate: int = 1, per: float = 3.0, key: Optional[Callable[[discord.Interaction], Any]] = None) -> Callable:
    """
    Decorator for slash commands with dynamic cooldown and automatic owner bypass.
    """
    def cooldown_factory(interaction: discord.Interaction) -> Optional[app_commands.Cooldown]:
        if interaction.user.id == config.OWNER_ID:
            return None
        return app_commands.Cooldown(rate, per)

    return app_commands.checks.dynamic_cooldown(cooldown_factory, key=key)


def ai_cooldown(user_rate: int = 1, user_per: float = 2.0) -> Callable:
    """
    Decorator for AI commands:
    - 1 use / 2s per user (dynamic cooldown with owner bypass)
    - 30 uses / 1 min globally across the entire bot
    """
    def decorator(func: Callable) -> Callable:
        # 1. Attach dynamic user cooldown (1 use / 2s)
        def user_cooldown_factory(interaction: discord.Interaction) -> Optional[app_commands.Cooldown]:
            if interaction.user.id == config.OWNER_ID:
                return None
            return app_commands.Cooldown(user_rate, user_per)

        # 2. Attach global check for the 30 req/min bot-wide limiter
        async def global_ai_check(interaction: discord.Interaction) -> bool:
            limiter = GlobalRateLimiter.get_instance()
            if limiter:
                limiter.check_ai_global_rate_limit(interaction.user.id)
            return True

        func = app_commands.checks.dynamic_cooldown(user_cooldown_factory)(func)
        func = app_commands.check(global_ai_check)(func)
        return func

    return decorator
