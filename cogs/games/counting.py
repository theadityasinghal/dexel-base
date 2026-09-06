import ast
import asyncio
import logging
import math
import operator
import time
from typing import Any, Dict, Optional, Tuple
import discord
from discord import app_commands
from discord.ext import commands
import hyperparams
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.ui import COLOR_DEFAULT, create_v2_card_view, EMOJI_REPLY, EMOJI_REPLYCONT

logger = logging.getLogger("dexel.counting")

ALLOWED_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def safe_eval(expr: str) -> Any:
    """
    Evaluate a restricted arithmetic expression safely.
    Raises ValueError, SyntaxError, RecursionError, etc. if invalid or disallowed.
    """
    if not expr or len(expr) > hyperparams.COUNTING_MAX_EXPR_LEN:
        raise ValueError("invalid expression length")
    node = ast.parse(expr, mode="eval").body
    res = _eval_node(node)
    if isinstance(res, float):
        if math.isnan(res) or math.isinf(res):
            raise ValueError("invalid float result")
        if math.isclose(res, round(res), rel_tol=1e-9, abs_tol=1e-9):
            res = int(round(res))
    return res


def _eval_node(node: ast.AST, depth: int = 0) -> Any:
    if depth > 50:
        raise RecursionError("expression too deep")
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        raise ValueError("non-numeric constant")
    if isinstance(node, ast.BinOp) and type(node.op) in ALLOWED_OPS:
        left = _eval_node(node.left, depth + 1)
        right = _eval_node(node.right, depth + 1)
        return ALLOWED_OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in ALLOWED_OPS:
        return ALLOWED_OPS[type(node.op)](_eval_node(node.operand, depth + 1))
    raise ValueError("disallowed expression")


def _format_result(val: Any) -> str:
    """Safely format numeric result without float conversion overflow."""
    s = str(val)
    if len(s) > 40:
        return s[:37] + "..."
    return s


@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
@app_commands.allowed_installs(guilds=True, users=False)
class Counting(commands.GroupCog, name="counting", description="Configure the counting game"):
    """Server counting game cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._locks: Dict[int, asyncio.Lock] = {}
        # guild_id -> (config_dict, expires_at)
        self._config_cache: Dict[int, Tuple[Dict[str, Any], float]] = {}
        self._cache_ttl: float = 300.0

    async def cog_load(self) -> None:
        """Ensure counting columns exist on startup/reload."""
        db = await self._get_db()
        if db and hasattr(db, "pool") and db.pool:
            try:
                await db.pool.execute(
                    """
                    ALTER TABLE counting ADD COLUMN IF NOT EXISTS channel_id BIGINT;
                    ALTER TABLE counting ADD COLUMN IF NOT EXISTS current_count BIGINT NOT NULL DEFAULT 0;
                    ALTER TABLE counting ADD COLUMN IF NOT EXISTS last_user_id BIGINT;
                    ALTER TABLE counting ADD COLUMN IF NOT EXISTS last_message_id BIGINT DEFAULT NULL;
                    ALTER TABLE counting ADD COLUMN IF NOT EXISTS high_score BIGINT NOT NULL DEFAULT 0;
                    ALTER TABLE counting ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
                    ALTER TABLE counting ALTER COLUMN current_count TYPE BIGINT;
                    ALTER TABLE counting ALTER COLUMN high_score TYPE BIGINT;
                    """
                )
            except Exception as e:
                logger.debug(f"Auto-migration check on cog_load: {e}")

    def invalidate_config_cache(self, guild_id: int) -> None:
        """Clear cached counting config for a guild."""
        self._config_cache.pop(guild_id, None)

    def _get_lock(self, guild_id: int) -> asyncio.Lock:
        if guild_id not in self._locks:
            self._locks[guild_id] = asyncio.Lock()
        return self._locks[guild_id]

    async def _get_db(self) -> Any:
        if hasattr(self.bot, "get_db"):
            return await self.bot.get_db()
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "supabase_db", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.supabase_db)
        return db

    async def _get_config(self, guild_id: int, db: Optional[Any] = None) -> Dict[str, Any]:
        """Fetch counting config with fast in-memory caching."""
        now = time.time()
        cached = self._config_cache.get(guild_id)
        if cached:
            cfg, expires_at = cached
            if now < expires_at:
                return cfg

        if db is None:
            db = await self._get_db()
        if not db:
            return {
                "guild_id": guild_id,
                "channel_id": None,
                "current_count": 0,
                "last_user_id": None,
                "last_message_id": None,
                "high_score": 0,
            }

        cfg = await db.get_counting_config(guild_id)
        self._config_cache[guild_id] = (cfg, now + self._cache_ttl)
        return cfg

    def _check_admin(self, interaction: discord.Interaction) -> bool:
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return False
        if interaction.user.id == guild.owner_id:
            return True
        return interaction.user.guild_permissions.manage_guild

    async def _safe_react(self, message: discord.Message, emoji: str) -> None:
        try:
            await message.add_reaction(emoji)
        except (discord.HTTPException, discord.Forbidden):
            pass

    async def _safe_send_reply(self, message: discord.Message, content: str) -> None:
        try:
            await message.channel.send(
                content,
                reference=message.to_reference(fail_if_not_exists=False),
                mention_author=False,
            )
        except (discord.HTTPException, discord.Forbidden):
            pass

    # =========================================================================
    # SLASH COMMANDS
    # =========================================================================

    @app_commands.command(name="setup", description="Open the interactive Counting Game Control Center")
    @app_commands.default_permissions(manage_guild=True)
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def setup(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if not guild:
            return

        if not self._check_admin(interaction):
            err_view = create_v2_card_view(
                title="🔒 Permission Required",
                description="You require the **Manage Server** permission to configure the Counting game.",
                accent_color=discord.Color.red(),
            )
            await interaction.response.send_message(view=err_view, ephemeral=True)
            return

        db = await self._get_db()
        if not db:
            err_view = create_v2_card_view(
                title="⚠️ Service Unavailable",
                description="Database service is currently unavailable.",
                accent_color=discord.Color.orange(),
            )
            await interaction.response.send_message(view=err_view, ephemeral=True)
            return

        config = await self._get_config(guild.id, db=db)
        from cogs.games.counting_ui import CountingDashboardView
        dashboard = CountingDashboardView(self.bot, interaction.user.id, guild, config)
        await interaction.response.send_message(view=dashboard)

    @app_commands.command(name="reset", description="Reset the count back to 0")
    @app_commands.default_permissions(manage_guild=True)
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def reset(self, interaction: discord.Interaction) -> None:
        if not self._check_admin(interaction):
            err_view = create_v2_card_view(
                title="🔒 Permission Required",
                description="You require the **Manage Server** permission to reset the Counting game.",
                accent_color=discord.Color.red(),
            )
            await interaction.response.send_message(view=err_view, ephemeral=True)
            return

        await interaction.response.defer()
        db = await self._get_db()
        if not db or not interaction.guild_id:
            err_view = create_v2_card_view(
                title="⚠️ Service Unavailable",
                description="Database service is currently unavailable.",
                accent_color=discord.Color.orange(),
            )
            await interaction.followup.send(view=err_view, ephemeral=True)
            return

        config = await self._get_config(interaction.guild_id, db=db)
        if not config or config.get("channel_id") is None:
            err_view = create_v2_card_view(
                title="Counting Not Configured",
                description="Counting isn't set up yet for this server. Use `/counting setup` first.",
            )
            await interaction.followup.send(view=err_view)
            return

        high_score = config.get("high_score") or 0
        await db.reset_count(interaction.guild_id)
        self.invalidate_config_cache(interaction.guild_id)

        desc = (
            f"{EMOJI_REPLY} The server counting score has been reset to **0**.\n"
            f"{EMOJI_REPLY} High score preserved: **{high_score}**"
        )
        reset_view = create_v2_card_view(
            title="Count Reset",
            description=desc,
        )
        await interaction.followup.send(view=reset_view)

    @app_commands.command(name="disable", description="Disable the counting game for this server")
    @app_commands.default_permissions(manage_guild=True)
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def disable(self, interaction: discord.Interaction) -> None:
        if not self._check_admin(interaction):
            err_view = create_v2_card_view(
                title="🔒 Permission Required",
                description="You require the **Manage Server** permission to disable the Counting game.",
                accent_color=discord.Color.red(),
            )
            await interaction.response.send_message(view=err_view, ephemeral=True)
            return

        await interaction.response.defer()
        db = await self._get_db()
        if not db or not interaction.guild_id:
            err_view = create_v2_card_view(
                title="⚠️ Service Unavailable",
                description="Database service is currently unavailable.",
                accent_color=discord.Color.orange(),
            )
            await interaction.followup.send(view=err_view, ephemeral=True)
            return

        await db.disable_counting_channel(interaction.guild_id)
        self.invalidate_config_cache(interaction.guild_id)

        card_view = create_v2_card_view(
            title="Counting Game Disabled",
            description="The counting minigame has been disabled for this server.",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=card_view)

    @app_commands.command(name="stats", description="View current counting streak and high score")
    @require_bot_in_guild()
    @command_cooldown(1, 3.0)
    async def stats(self, interaction: discord.Interaction) -> None:
        if not interaction.guild_id:
            return
        await interaction.response.defer()
        config = await self._get_config(interaction.guild_id)
        if not config or config.get("channel_id") is None:
            card_view = create_v2_card_view(
                title="Counting Not Configured",
                description="Counting is not set up on this server. An admin can run `/counting setup`.",
            )
            await interaction.followup.send(view=card_view)
            return

        channel_id = config.get("channel_id")
        current_count = config.get("current_count") or 0
        high_score = config.get("high_score") or 0
        last_user_id = config.get("last_user_id")

        last_user_str = f"<@{last_user_id}>" if last_user_id else "*None*"
        channel_str = f"<#{channel_id}>" if channel_id else "*None*"

        desc = (
            f"{EMOJI_REPLY} **Channel**: {channel_str}\n"
            f"{EMOJI_REPLYCONT} **Current Count**: **{current_count}**\n"
            f"{EMOJI_REPLYCONT} **Next Expected**: **{current_count + 1}**\n"
            f"{EMOJI_REPLYCONT} **High Score**: **{high_score}**\n"
            f"{EMOJI_REPLY} **Last Counter**: {last_user_str}"
        )
        card_view = create_v2_card_view(
            title="📊 Server Counting Stats",
            description=desc,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=card_view)

    # =========================================================================
    # EVENT LISTENERS
    # =========================================================================

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return

        # 1. Fast in-memory check (nanoseconds): bypass DB and lock for non-counting messages
        now = time.time()
        cached = self._config_cache.get(message.guild.id)
        if cached:
            cfg, expires_at = cached
            if now < expires_at and cfg.get("channel_id") != message.channel.id:
                return

        content = message.content.strip()
        if not content:
            return

        # 2. Attempt to parse number or arithmetic expression
        try:
            result = safe_eval(content)
        except (ValueError, SyntaxError, ZeroDivisionError, TypeError, OverflowError, RecursionError, MemoryError):
            return

        db = await self._get_db()
        if not db:
            return

        react_emoji: Optional[str] = None
        reset_message: Optional[str] = None

        # 3. Synchronize concurrent count operations for this guild
        async with self._get_lock(message.guild.id):
            config = await self._get_config(message.guild.id, db=db)
            if not config or config.get("channel_id") != message.channel.id:
                return

            current_count = config.get("current_count") or 0
            last_user_id = config.get("last_user_id")
            high_score = config.get("high_score") or 0
            expected = current_count + 1

            # Check consecutive user rule (cannot count twice in a row if count > 0)
            if last_user_id == message.author.id and current_count > 0:
                await db.reset_count(message.guild.id)
                self._config_cache[message.guild.id] = (
                    {
                        **config,
                        "current_count": 0,
                        "last_user_id": None,
                        "last_message_id": None,
                    },
                    time.time() + self._cache_ttl,
                )
                react_emoji = "❌"
                reset_message = (
                    f"You cannot count twice in a row, {message.author.mention}! "
                    f"Count reset to **0** (previous streak: **{current_count}**"
                    + (f", high score: **{high_score}**" if high_score > 0 else "")
                    + ")."
                )
            elif result == expected:
                new_high = max(high_score, expected)
                await db.advance_count(message.guild.id, message.author.id, expected, message.id)
                self._config_cache[message.guild.id] = (
                    {
                        **config,
                        "current_count": expected,
                        "last_user_id": message.author.id,
                        "last_message_id": message.id,
                        "high_score": new_high,
                    },
                    time.time() + self._cache_ttl,
                )
                react_emoji = "✅"
            else:
                await db.reset_count(message.guild.id)
                self._config_cache[message.guild.id] = (
                    {
                        **config,
                        "current_count": 0,
                        "last_user_id": None,
                        "last_message_id": None,
                    },
                    time.time() + self._cache_ttl,
                )
                react_emoji = "❌"
                got_str = _format_result(result)
                reset_message = (
                    f"Wrong number! Expected **{expected}**, got **{got_str}**. "
                    f"Count reset to **0** (previous streak: **{current_count}**"
                    + (f", high score: **{high_score}**" if high_score > 0 else "")
                    + ")."
                )

        # 4. Asynchronously dispatch Discord HTTP calls outside of the lock to prevent bottlenecking
        if react_emoji:
            asyncio.create_task(self._safe_react(message, react_emoji))
        if reset_message:
            asyncio.create_task(self._safe_send_reply(message, reset_message))

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Anti-griefing: notify channel if the last valid count was deleted."""
        if payload.guild_id is None:
            return

        cfg = await self._get_config(payload.guild_id)
        if not cfg or cfg.get("channel_id") != payload.channel_id:
            return

        last_msg_id = cfg.get("last_message_id")
        curr_count = cfg.get("current_count") or 0
        if last_msg_id and payload.message_id == last_msg_id and curr_count > 0:
            channel = self.bot.get_channel(payload.channel_id)
            if channel and isinstance(channel, (discord.TextChannel, discord.Thread)):
                last_user = f"<@{cfg.get('last_user_id')}>" if cfg.get("last_user_id") else "A user"
                asyncio.create_task(
                    self._safe_channel_send(
                        channel,
                        f"⚠️ The last count (**{curr_count}** by {last_user}) was deleted! "
                        f"The next expected number is still **{curr_count + 1}**.",
                    )
                )

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        """Anti-griefing: alert channel if the last count message was edited."""
        guild_id = payload.guild_id
        if not guild_id and isinstance(payload.data, dict) and "guild_id" in payload.data:
            try:
                guild_id = int(payload.data["guild_id"])
            except (ValueError, TypeError):
                guild_id = None
        if not guild_id:
            return

        cfg = await self._get_config(guild_id)
        if not cfg or cfg.get("channel_id") != payload.channel_id:
            return

        last_msg_id = cfg.get("last_message_id")
        curr_count = cfg.get("current_count") or 0
        if last_msg_id and payload.message_id == last_msg_id and curr_count > 0:
            channel = self.bot.get_channel(payload.channel_id)
            if channel and isinstance(channel, (discord.TextChannel, discord.Thread)):
                asyncio.create_task(
                    self._safe_channel_send(
                        channel,
                        f"⚠️ The last count (**{curr_count}**) was edited. "
                        f"The next expected number remains **{curr_count + 1}**.",
                    )
                )

    async def _safe_channel_send(self, channel: Any, content: str) -> None:
        try:
            await channel.send(content)
        except (discord.HTTPException, discord.Forbidden):
            pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Counting(bot))