import asyncio
import logging
import os
from datetime import datetime
from typing import Any, Optional

import asyncpg
import discord
from discord import app_commands
from discord.ext import commands

import utils.llm_pool  # noqa: F401  (applies the google.genai aclose patch before any client exists)
from config import config, BASE_DIR
from utils.command_tree import CommandTree
from utils.db import DatabaseManager
from utils.error_logger import ErrorLogger, DiscordErrorLoggingHandler
from utils.errors import setup_error_handler
from utils.guild_registry import GuildRegistry
from utils.invite_tracker import InviteTracker
from utils.members import MemberLoader
from utils.rate_limiter import GlobalRateLimiter
from utils.response_logger import ResponseLogger
from utils.ui import setup_modal_error_handling

logger = logging.getLogger("dexel")

LOCAL_DB_HOSTS = ("localhost", "127.0.0.1", "::1", "postgres", "db")


def database_ssl_mode(db_url: str) -> Optional[str]:
    """TLS for the Postgres pool: required for remote hosts, off for local ones (Docker, Homebrew).

    DATABASE_SSL=true/false overrides the guess."""
    mode = os.getenv("DATABASE_SSL", "auto").lower()
    if mode != "auto":
        return "require" if mode in ("1", "true", "yes") else None
    host = db_url.split("@")[-1].split("/")[0].rsplit(":", 1)[0].strip("[]") if "@" in db_url else ""
    return None if host in LOCAL_DB_HOSTS else "require"


class Dexel(commands.Bot):
    """Main Dexel Discord Bot client."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        # Presence is a privileged intent and only feeds the status line on /profile.
        intents.presences = os.getenv("ENABLE_PRESENCE_INTENT", "false").lower() in ("true", "1", "yes")

        super().__init__(
            command_prefix="!",
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            help_command=None,
            # Ready stays fast; MemberLoader fills every server's member list in the background.
            chunk_guilds_at_startup=False,
            tree_cls=CommandTree,
        )

        self.db_pool: asyncpg.Pool | None = None
        self.db_manager: DatabaseManager | None = None
        self._db_supervisor_task: asyncio.Task | None = None
        self.rate_limiter: GlobalRateLimiter = GlobalRateLimiter(self)
        self.invite_tracker: InviteTracker = InviteTracker()
        self.member_loader: MemberLoader = MemberLoader(self)
        self.guild_registry: GuildRegistry = GuildRegistry(self)
        self.start_time: datetime = discord.utils.utcnow()
        self._background_tasks: set[asyncio.Task] = set()
        self._discord_err_handler: DiscordErrorLoggingHandler | None = None

    def get_db(self) -> DatabaseManager | None:
        """The active DatabaseManager, or None while the database is unreachable. Not a coroutine."""
        if self.db_manager:
            return self.db_manager
        if self.db_pool:
            self.db_manager = DatabaseManager(self.db_pool)
            self.db_manager.bot = self
            return self.db_manager
        return None

    async def on_error(self, event_method: str, *args: Any, **kwargs: Any) -> None:
        """Global listener for unhandled exceptions in event listeners."""
        logger.error(f"Unhandled exception in listener '{event_method}'", exc_info=True)
        try:
            await ErrorLogger.log_event_error(self, event_method, *args, **kwargs)
        except Exception:
            pass

    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: discord.app_commands.Command | discord.app_commands.ContextMenu,
    ) -> None:
        """Global listener triggered upon successful slash command execution."""
        await ResponseLogger.log_command(self, interaction, command=command)

    async def _warm_gate_caches(self) -> None:
        """Reload commandGate and configGate caches from the database (startup and after reconnect)."""
        from utils.command_gate import CommandGate

        self.guild_registry.invalidate(None)
        for r in await self.db_manager.get_all_guild_command_rules():
            CommandGate.set_cached_rules(r["guild_id"], r["modules"], r["commands"])
        await self.guild_registry.warm()

    async def _connect_database(self, db_url: str) -> None:
        """Open the pool, create the tables and load what reads from the database. The pool is only published
        once all of that worked, so the reconnect supervisor never mistakes a half-set-up pool for a healthy one."""
        pool = await asyncpg.create_pool(
            db_url,
            ssl=database_ssl_mode(db_url),
            statement_cache_size=0,
            timeout=8.0,
            command_timeout=15.0,
            max_inactive_connection_lifetime=300.0,
            min_size=1,
            max_size=10,
        )
        try:
            manager = DatabaseManager(pool)
            manager.bot = self
            await manager.create_tables()
        except BaseException:
            await pool.close()
            raise
        self.db_pool = pool
        self.db_manager = manager
        await self.rate_limiter.load_blacklists()
        try:
            await self._warm_gate_caches()
        except Exception as e:
            logger.warning(f"Gate cache warm-up failed: {e}")
        try:
            from utils.censor import warmup_censor_cache
            await warmup_censor_cache(self)
        except Exception as e:
            logger.debug(f"Censor cache warm-up: {e}")

    async def _db_reconnect_supervisor(self) -> None:
        """Checks the database every 30 s and reconnects (with back-off) after it went away."""
        db_url = config.DATABASE_URL
        backoff = 5.0
        while not self.is_closed():
            try:
                if self.db_pool:
                    try:
                        async with self.db_pool.acquire(timeout=5.0) as conn:
                            await conn.fetchval("SELECT 1")
                        backoff = 5.0
                        await asyncio.sleep(30.0)
                        continue
                    except Exception as ping_err:
                        logger.warning(f"Database heartbeat failed: {ping_err}. Reconnecting...")
                        try:
                            await self.db_pool.close()
                        except Exception:
                            pass
                        self.db_pool = None
                        self.db_manager = None
                await self._connect_database(db_url)
                logger.info("Reconnected to the database.")
                backoff = 5.0
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"Database reconnect failed ({e}). Retrying in {backoff:.0f}s...")
                await asyncio.sleep(backoff)
                backoff = min(60.0, backoff * 1.5)

    async def setup_hook(self) -> None:
        ErrorLogger.set_bot(self)
        self._discord_err_handler = DiscordErrorLoggingHandler(self)
        logging.getLogger().addHandler(self._discord_err_handler)

        setup_error_handler(self)
        setup_modal_error_handling()

        # Every slash command: rate limits and blacklists, then the module's commandGate and configGate.
        async def global_tree_interaction_check(interaction: discord.Interaction) -> bool:
            from utils.decorators import is_unjoined_guild, make_interaction_ephemeral

            # User-app use in a server Dexel isn't in: answers are always private
            if is_unjoined_guild(interaction):
                make_interaction_ephemeral(interaction)

            if not self.rate_limiter.check_interaction(interaction):
                return False

            if (
                interaction.guild_id
                and getattr(interaction, "command", None)
                and interaction.type is not discord.InteractionType.autocomplete
                and not is_unjoined_guild(interaction)
            ):
                cmd_name = getattr(interaction.command, "qualified_name", None) or getattr(interaction.command, "name", "")
                if cmd_name:
                    from utils.command_gate import CommandGate, send_gate_rejection
                    channel = getattr(interaction, "channel", None)
                    parent = getattr(channel, "parent", None)
                    allowed, reason, notice = await CommandGate.is_command_allowed(
                        self,
                        interaction.guild_id,
                        getattr(interaction, "channel_id", None),
                        cmd_name,
                        parent_channel_id=getattr(channel, "parent_id", None),
                        member=interaction.user if isinstance(interaction.user, discord.Member) else None,
                        category_id=getattr(channel, "category_id", None) or getattr(parent, "category_id", None),
                    )
                    if not allowed:
                        if notice:
                            await send_gate_rejection(interaction, notice, title="Notice")
                        else:
                            await send_gate_rejection(interaction, reason or "This command is currently disabled in this server.")
                        return False
            return True

        self.tree.interaction_check = global_tree_interaction_check

        # Buttons/selects on posted panels obey their module's commandGate too
        from utils.command_gate import install_component_gate
        install_component_gate()

        db_url = config.DATABASE_URL
        if db_url:
            for attempt in (1, 2):
                try:
                    logger.info(f"Connecting to the database (attempt {attempt}/2)...")
                    await self._connect_database(db_url)
                    logger.info("Database pool connected and tables verified.")
                    break
                except Exception as db_err:
                    logger.warning(f"Database connection attempt {attempt} failed: {db_err}")
                    if attempt == 1:
                        await asyncio.sleep(2)
                    elif "db." in db_url and ".supabase.co" in db_url:
                        logger.error(
                            "Database connection failed. Note: 'db.<ref>.supabase.co:5432' is IPv6-only. "
                            "On an IPv4 network use the Supabase Connection Pooler URI "
                            "(aws-0-<region>.pooler.supabase.com:6543) in DATABASE_URL instead."
                        )
                    else:
                        logger.error("Could not connect to the database. Running in degraded mode and retrying in the background.")
            self._db_supervisor_task = asyncio.create_task(self._db_reconnect_supervisor())
        else:
            logger.warning("No DATABASE_URL found in configuration.")

        # Load every extension under cogs/
        cogs_dir = BASE_DIR / "cogs"
        for dirpath, _, filenames in os.walk(cogs_dir):
            for filename in sorted(filenames):
                if filename.endswith(".py") and not filename.startswith("__"):
                    rel_path = os.path.relpath(os.path.join(dirpath, filename), BASE_DIR)
                    module = rel_path[:-3].replace(os.sep, ".")
                    try:
                        await self.load_extension(module)
                        logger.info(f"Loaded extension: {module}")
                    except Exception as e:
                        logger.error(f"Failed to load extension {module}: {e}", exc_info=True)

        self._bind_all_cog_loop_error_handlers()

        # Commands show in every context; who may run them is decided by utils/permissions.py, not Discord.
        universal_contexts = app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True)
        universal_installs = app_commands.AppInstallationType(guild=True, user=True)
        for cmd in self.tree.get_commands():
            cmd.default_permissions = None
            cmd.allowed_contexts = universal_contexts
            cmd.allowed_installs = universal_installs
            for child_cmd in getattr(cmd, "commands", None) or []:
                if hasattr(child_cmd, "default_permissions"):
                    child_cmd.default_permissions = None

        if config.GUILD_ID:
            guild = discord.Object(id=int(config.GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            logger.info(f"Synced {len(synced)} command(s) to target guild ({config.GUILD_ID})")
        else:
            synced = await self.tree.sync()
            logger.info(f"Synced {len(synced)} command(s) globally")

    def _bind_all_cog_loop_error_handlers(self) -> None:
        """Bind error logging and auto-restart to every background task loop of every cog."""
        from discord.ext import tasks

        bound = 0
        for cog_name, cog in self.cogs.items():
            for attr_name in dir(cog):
                try:
                    attr = getattr(cog, attr_name, None)
                    if isinstance(attr, tasks.Loop):
                        ErrorLogger.bind_loop_error_handler(
                            loop=attr, name=f"{cog_name}.{attr_name}", bot=self, restart=True, backoff_seconds=60.0,
                        )
                        bound += 1
                except Exception:
                    pass
        logger.info(f"Bound the error supervisor to {bound} background task loop(s).")

    async def close(self) -> None:
        if self._db_supervisor_task and not self._db_supervisor_task.done():
            self._db_supervisor_task.cancel()
            try:
                await self._db_supervisor_task
            except (asyncio.CancelledError, Exception):
                pass
            self._db_supervisor_task = None

        try:
            from utils.feeds_service import close_http_client
            await close_http_client()
        except Exception:
            pass

        if self._discord_err_handler:
            try:
                logging.getLogger().removeHandler(self._discord_err_handler)
            except Exception:
                pass
            self._discord_err_handler = None

        for t in list(self._background_tasks):
            if not t.done():
                t.cancel()
        self._background_tasks.clear()

        # Flush activity buffers before the pool closes
        activity_cog = self.get_cog("activity")
        if activity_cog and hasattr(activity_cog, "flush_buffers"):
            try:
                await activity_cog.flush_buffers()
            except Exception as e:
                logger.warning(f"Activity buffer flush on shutdown: {e}")

        await super().close()

        if self.db_pool:
            await self.db_pool.close()
            logger.info("Closed database connection pool.")

    async def on_guild_join(self, guild: discord.Guild) -> None:
        self.member_loader.load_one(guild)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """Drop gate cache entries for guilds the bot has left."""
        self.guild_registry.evict(guild.id)

    async def on_ready(self) -> None:
        logger.info(f"Dexel bot is live as {self.user} (ID: {self.user.id if self.user else 'Unknown'})")
        # Every ready, not just the first: a fresh IDENTIFY rebuilds the guild cache without members.
        self.member_loader.start()


async def main() -> None:
    discord.utils.setup_logging()
    for noisy_logger in ("httpx", "httpcore", "urllib3", "asyncpg"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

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
        import signal

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, lambda: asyncio.create_task(bot.close()))
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        await bot.start(config.DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
