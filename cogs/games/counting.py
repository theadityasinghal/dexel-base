import ast
import operator
from typing import Any
import discord
from discord import app_commands
from discord.ext import commands
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown

ALLOWED_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def safe_eval(expr: str) -> Any:
    """Evaluate a restricted arithmetic expression. Raises ValueError/SyntaxError if invalid."""
    node = ast.parse(expr, mode="eval").body
    return _eval_node(node)


def _eval_node(node: ast.AST) -> Any:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        raise ValueError("non-numeric constant")
    if isinstance(node, ast.BinOp) and type(node.op) in ALLOWED_OPS:
        return ALLOWED_OPS[type(node.op)](_eval_node(node.left), _eval_node(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in ALLOWED_OPS:
        return ALLOWED_OPS[type(node.op)](_eval_node(node.operand))
    raise ValueError("disallowed expression")


from utils.ui import COLOR_DEFAULT, create_v2_card_view


class Counting(commands.GroupCog, name="counting", description="Configure the counting game"):
    """Server counting game cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    @app_commands.command(name="setup", description="Set the counting channel for this server")
    @command_cooldown(1, 3.0)
    @app_commands.checks.has_permissions(manage_guild=True)
    @require_bot_in_guild()
    async def setup(self, interaction: discord.Interaction, channel: discord.TextChannel) -> None:
        await interaction.response.defer()
        db = await self._get_db()
        if not db or not interaction.guild_id:
            await interaction.followup.send("Database service unavailable.")
            return

        await db.set_counting_channel(interaction.guild_id, channel.id)
        card_view = create_v2_card_view(
            title="Counting Game Configured",
            description=f"Counting channel set to {channel.mention}.\nThe next expected number is **1**.",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=card_view)

    @app_commands.command(name="reset", description="Reset the count back to 0")
    @command_cooldown(1, 3.0)
    @app_commands.checks.has_permissions(manage_guild=True)
    @require_bot_in_guild()
    async def reset(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db = await self._get_db()
        if not db or not interaction.guild_id:
            await interaction.followup.send("Database service unavailable.")
            return

        config = await db.get_counting_config(interaction.guild_id)
        if not config or config["channel_id"] is None:
            err_view = create_v2_card_view(
                title="Counting Not Configured",
                description="Counting isn't set up yet for this server. Use `/counting setup` first.",
            )
            await interaction.followup.send(view=err_view)
            return

        await db.reset_count(interaction.guild_id)
        reset_view = create_v2_card_view(
            title="Count Reset",
            description="The server counting score has been reset to **0**.",
        )
        await interaction.followup.send(view=reset_view)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return

        db = await self._get_db()
        if not db:
            return

        config = await db.get_counting_config(message.guild.id)
        if not config or config["channel_id"] != message.channel.id:
            return

        # Attempt to parse number or arithmetic expression
        try:
            result = safe_eval(message.content.strip())
        except (ValueError, SyntaxError, ZeroDivisionError, TypeError):
            return

        expected = (config["current_count"] or 0) + 1

        if result == expected:
            await db.advance_count(message.guild.id, message.author.id, expected)
            try:
                await message.add_reaction("✅")
            except discord.HTTPException:
                pass
        else:
            await db.reset_count(message.guild.id)
            try:
                await message.add_reaction("❌")
                await message.reply(
                    f"Wrong number! Expected **{expected}**, got **{result:g}**. Count reset to **0**.",
                    mention_author=False,
                )
            except discord.HTTPException:
                pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Counting(bot))