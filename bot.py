import asyncio
import os
import logging
from typing import Any
import asyncpg
import discord
from discord.ext import commands

from config import config, BASE_DIR
from utils.db import DatabaseManager
from utils.error_logger import ErrorLogger, DiscordErrorLoggingHandler
from utils.errors import setup_error_handler
from utils.rate_limiter import GlobalRateLimiter
from utils.response_logger import ResponseLogger

logger = logging.getLogger("dexel")


class Dexel(commands.Bot):
    """Main Dexel Discord Bot client."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.presences = True

        super().__init__(
            command_prefix="!",
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
        )

        self.db_pool: asyncpg.Pool | None = None
        self.db_manager: DatabaseManager | None = None
        self.rate_limiter: GlobalRateLimiter = GlobalRateLimiter(self)
        self.start_time: discord.datetime = discord.utils.utcnow()

    def get_db(self) -> DatabaseManager | None:
        """Accessor returning the active DatabaseManager instance."""
        if self.db_manager:
            return self.db_manager
        if self.db_pool:
            self.db_manager = DatabaseManager(self.db_pool)
            return self.db_manager
        return None

    async def on_error(self, event_method: str, *args: Any, **kwargs: Any) -> None:
        """Global listener for unhandled exceptions in event listeners."""
        logger.error(f"Unhandled exception in listener '{event_method}'", exc_info=True)
        try:
            await ErrorLogger.log_event_error(self, event_method, *args, **kwargs)
        except Exception:
            pass

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        """Global listener for prefix command errors."""
        if isinstance(error, commands.CommandNotFound):
            return
        try:
            await ErrorLogger.log_error(
                self,
                error=error,
                message=ctx.message,
                context=f"Prefix Command `{ctx.command or ctx.invoked_with}`",
                is_rate_limit=isinstance(error, commands.CommandOnCooldown),
            )
        except Exception:
            pass

    async def on_command_completion(self, ctx: commands.Context) -> None:
        """Global listener triggered upon successful prefix command execution."""
        if not ctx.author.bot and self.db_manager:
            try:
                await self.db_manager.increment_command_stats(ctx.author.id)
            except Exception as e:
                logger.debug(f"Error incrementing command stats on prefix command: {e}")

    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: discord.app_commands.Command | discord.app_commands.ContextMenu,
    ) -> None:
        """Global listener triggered upon successful slash command execution."""
        await ResponseLogger.log_command(self, interaction, command=command)

    async def setup_hook(self) -> None:
        # Register bot instance with ErrorLogger and attach custom Discord error logging handler
        ErrorLogger.set_bot(self)
        discord_err_handler = DiscordErrorLoggingHandler(self)
        logging.getLogger().addHandler(discord_err_handler)

        # Setup global application command error handler
        setup_error_handler(self)

        # Attach global tree interaction check (rate limiting & blacklist enforcement)
        async def global_tree_interaction_check(interaction: discord.Interaction) -> bool:
            return self.rate_limiter.check_interaction(interaction)

        self.tree.interaction_check = global_tree_interaction_check

        # Initialize PostgreSQL asyncpg connection pool (any Postgres DSN works)
        db_url = config.DATABASE_URL
        if db_url:
            # Local Postgres (Docker, Homebrew) usually has no TLS — only require SSL for remote hosts
            db_host = db_url.split("@")[-1].split(":")[0] if "@" in db_url else ""
            ssl_mode = os.getenv("DATABASE_SSL", "auto").lower()
            if ssl_mode == "auto":
                use_ssl = None if db_host in ("localhost", "127.0.0.1", "::1", "postgres", "db") else "require"
            else:
                use_ssl = "require" if ssl_mode in ("1", "true", "yes") else None

            max_retries = 2
            for attempt in range(1, max_retries + 1):
                try:
                    logger.info(f"Connecting to database pool (attempt {attempt}/{max_retries})...")
                    self.db_pool = await asyncpg.create_pool(
                        db_url,
                        ssl=use_ssl,
                        statement_cache_size=0,
                        timeout=8.0,
                        command_timeout=15.0,
                        min_size=1,
                        max_size=10,
                    )
                    self.db_manager = DatabaseManager(self.db_pool)
                    await self.db_manager.create_tables()
                    await self.rate_limiter.load_blacklists()
                    logger.info("Database pool connected and tables verified.")
                    break
                except Exception as db_err:
                    logger.warning(f"Database connection attempt {attempt} failed: {db_err}")
                    if attempt < max_retries:
                        await asyncio.sleep(2)
                    else:
                        if "db." in db_url and ".supabase.co" in db_url:
                            logger.error(
                                "Database connection timed out. Note: 'db.<ref>.supabase.co:5432' is IPv6-only. "
                                "If your network/ISP is IPv4, use the Supabase Connection Pooler URI "
                                "(aws-0-<region>.pooler.supabase.com:6543) in DATABASE_URL instead."
                            )
                        else:
                            logger.error("Could not establish database connection after retries. Proceeding in degraded mode.", exc_info=True)
        else:
            logger.warning("No DATABASE_URL found in configuration.")

        # Load all cogs dynamically from cogs/
        cogs_dir = BASE_DIR / "cogs"
        loaded_count = 0
        for dirpath, _, filenames in os.walk(cogs_dir):
            for filename in filenames:
                if filename.endswith(".py") and not filename.startswith("__"):
                    rel_path = os.path.relpath(os.path.join(dirpath, filename), BASE_DIR)
                    module = rel_path[:-3].replace(os.sep, ".")
                    try:
                        await self.load_extension(module)
                        loaded_count += 1
                        logger.info(f"Loaded extension: {module}")
                    except Exception as e:
                        logger.error(f"Failed to load extension {module}: {e}", exc_info=True)

        # Synchronize slash commands
        if config.GUILD_ID:
            guild = discord.Object(id=int(config.GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            logger.info(f"Synced {len(synced)} command(s) to target guild ({config.GUILD_ID})")
        else:
            synced = await self.tree.sync()
            logger.info(f"Synced {len(synced)} command(s) globally")

    async def close(self) -> None:
        if self.db_pool:
            await self.db_pool.close()
            logger.info("Closed database connection pool.")
        await super().close()

    async def on_ready(self) -> None:
        logger.info(f"Dexel bot is live as {self.user} (ID: {self.user.id if self.user else 'Unknown'})")


async def main() -> None:
    discord.utils.setup_logging()

    if not config.DISCORD_TOKEN:
        logger.error("DISCORD_TOKEN is missing! Please set it in your environment or .env file.")
        return
    if not config.DATABASE_URL:
        logger.warning("DATABASE_URL is not set — the bot will run in degraded mode (no persistence).")
    if not config.GOOGLE_LLM_API:
        logger.warning("GOOGLE_LLM_API is not set — all AI features (agent chat, tickets AI, summaries) will be disabled.")
    if not config.OWNER_ID:
        logger.warning("OWNER_ID is not set — owner-only commands and owner exemptions (rate limits, immunity) will be inactive.")

    async with Dexel() as bot:
        await bot.start(config.DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())