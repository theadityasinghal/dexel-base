import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Union
import discord
from discord import app_commands
from discord.ext import commands

from utils.decorators import require_bot_in_guild
import hyperparams
from utils.rate_limiter import ai_cooldown
from utils.llm import LLMHelper, build_server_info_prompt
from utils.ui import COLOR_DEFAULT, create_v2_card_view
from utils.ai_cache import ai_cache

VALID_MSG_TYPES = {discord.MessageType.default, discord.MessageType.reply}
ROUGH_TOKEN_LIMIT = 60_000


def parse_since(since_str: str) -> Optional[datetime]:
    """Parse duration string like 30m, 2h, 1d into a UTC cutoff datetime."""
    pattern = re.fullmatch(r"(\d+)\s*([mhdw])", since_str.strip().lower())
    if not pattern:
        return None

    value, unit = int(pattern.group(1)), pattern.group(2)
    delta_map = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
    delta = timedelta(**{delta_map[unit]: value})
    return datetime.now(timezone.utc) - delta


def relative_time(created_at: datetime) -> str:
    """Return a human-readable relative timestamp like '2h 5m ago'."""
    now = datetime.now(timezone.utc)
    age = now - created_at
    total_secs = int(age.total_seconds())

    if total_secs < 60:
        return f"{total_secs}s ago"
    elif total_secs < 3600:
        return f"{total_secs // 60}m ago"
    elif total_secs < 86400:
        h, m = total_secs // 3600, (total_secs % 3600) // 60
        return f"{h}h {m}m ago"
    else:
        d, h = total_secs // 86400, (total_secs % 86400) // 3600
        return f"{d}d {h}h ago"


def format_messages(messages: List[discord.Message]) -> str:
    """Format messages from oldest to newest into structured lines."""
    lines: List[str] = []
    for msg in messages:
        if msg.type not in VALID_MSG_TYPES or msg.author.bot:
            continue

        content = msg.content or ""
        if msg.attachments:
            names = ", ".join(a.filename for a in msg.attachments)
            content += f" [attachment: {names}]"
        if msg.embeds:
            content += " [embed]"

        if msg.reference and msg.type == discord.MessageType.reply:
            content = f"[replying to msg id {msg.reference.message_id}] " + content

        if not content.strip():
            continue

        time_str = relative_time(msg.created_at)
        lines.append(f"[{time_str}] {msg.author.display_name} ({msg.author.id}): {content}")

    return "\n".join(lines)


def build_prompt(formatted_text: str, topic: Optional[str]) -> str:
    base = (
        "You are acting as a conversation summariser.\n"
        "Summarize the following Discord conversation concisely.\n"
        "Messages are ordered oldest to newest.\n\n"
    )
    if topic:
        base += f"Focus your summary specifically on discussions related to: {topic}\n\n"
    base += f"Messages:\n{formatted_text}\n\nSummary:"
    return base


class SummarizeCog(commands.Cog):
    """Channel message summarization cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        from utils.decorators import should_be_ephemeral
        self.ctx_menu = app_commands.ContextMenu(
            name="Summarize with AI",
            callback=self.summarize_context_menu,
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
            allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
        )
        self.bot.tree.add_command(self.ctx_menu)

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.ctx_menu.name, type=self.ctx_menu.type)

    async def summarize_context_menu(self, interaction: discord.Interaction, message: discord.Message) -> None:
        """Message Context Menu callback: Summarize conversation surrounding this message."""
        from utils.decorators import should_be_ephemeral
        await interaction.response.defer(thinking=True, ephemeral=should_be_ephemeral(interaction))
        if await ai_cache.over_daily_limit(getattr(self.bot, "db_manager", None), interaction.user.id):
            await interaction.followup.send("You've used today's AI allowance. It resets at midnight UTC.", ephemeral=True)
            return
        raw_messages: List[discord.Message] = []
        try:
            async for msg in message.channel.history(limit=50, before=message.created_at + timedelta(seconds=1)):
                raw_messages.append(msg)
        except Exception as e:
            await interaction.followup.send(f"❌ Failed to fetch message context: {e}", ephemeral=True)
            return

        if not raw_messages:
            await interaction.followup.send("No message context found to summarize.", ephemeral=True)
            return

        raw_messages.reverse()
        formatted_text = format_messages(raw_messages)
        if not formatted_text.strip():
            await interaction.followup.send("No readable user messages found in recent context.", ephemeral=True)
            return

        if len(formatted_text) > ROUGH_TOKEN_LIMIT:
            formatted_text = formatted_text[-ROUGH_TOKEN_LIMIT:]

        db = getattr(self.bot, "db_manager", None)
        server_ctx = await build_server_info_prompt(db, interaction.guild) if interaction.guild else None
        base_prompt = build_prompt(formatted_text, topic=None)
        prompt = f"{server_ctx}\n\n{base_prompt}" if server_ctx else base_prompt

        response, tokens = await self.llm.askllm(prompt)
        if tokens > 0 and db:
            ai_cache.record_token_consumption(db, interaction.user.id, tokens)

        view = create_v2_card_view(
            title=f"Summary — Context around message by {message.author.display_name}",
            description=str(response),
            footer=f"{len(raw_messages)} messages summarized • Dexel AI",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view)

    @app_commands.command(name="summarize", description="Summarize recent messages from a channel.")
    @ai_cooldown(user_rate=1, user_per=2.0)
    @require_bot_in_guild()
    @app_commands.describe(
        channel="Channel to summarize",
        limit="Number of messages to fetch (default 100, max 500)",
        since="Time window, e.g. 30m, 2h, 1d, 7d",
        topic="Focus summary on a specific topic or keyword",
    )
    async def summarize(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        limit: Optional[int] = None,
        since: Optional[str] = None,
        topic: Optional[str] = None,
    ) -> None:
        await interaction.response.defer(thinking=True)

        if not interaction.guild or not interaction.guild.me:
            await interaction.followup.send("Command must be run inside a server.")
            return

        perms = channel.permissions_for(interaction.guild.me)
        if not perms.read_messages or not perms.read_message_history:
            await interaction.followup.send(
                f"I don't have permission to read messages in {channel.mention}."
            )
            return
        # The summary is posted here, so the caller must be able to read the channel themselves.
        caller = interaction.user if isinstance(interaction.user, discord.Member) else None
        caller_perms = channel.permissions_for(caller) if caller else None
        if not caller_perms or not (caller_perms.view_channel and caller_perms.read_message_history):
            await interaction.followup.send(f"You can't read {channel.mention}, so I can't summarize it for you.")
            return
        if await ai_cache.over_daily_limit(getattr(self.bot, "db_manager", None), interaction.user.id):
            await interaction.followup.send("You've used today's AI allowance. It resets at midnight UTC.")
            return

        cutoff: Optional[datetime] = None
        if since:
            cutoff = parse_since(since)
            if cutoff is None:
                await interaction.followup.send(
                    "Couldn't parse `since`. Use formats like `30m`, `2h`, `1d`, `7d`, `2w`."
                )
                return
            effective_limit = min(limit or hyperparams.SUMMARIZE_MAX_MESSAGES, hyperparams.SUMMARIZE_MAX_MESSAGES)
        else:
            effective_limit = min(limit or 100, hyperparams.SUMMARIZE_MAX_MESSAGES)

        raw_messages: List[discord.Message] = []
        async for msg in channel.history(limit=effective_limit, oldest_first=False):
            if cutoff and msg.created_at < cutoff:
                break
            raw_messages.append(msg)

        if not raw_messages:
            await interaction.followup.send(
                f"No messages found in {channel.mention} for the given parameters."
            )
            return

        raw_messages.reverse()
        formatted_text = format_messages(raw_messages)

        if not formatted_text.strip():
            await interaction.followup.send(
                "No readable user messages found (all messages were bots or system messages)."
            )
            return

        if len(formatted_text) > ROUGH_TOKEN_LIMIT:
            formatted_text = formatted_text[-ROUGH_TOKEN_LIMIT:]

        db = getattr(self.bot, "db_manager", None)
        server_ctx = await build_server_info_prompt(db, interaction.guild)
        base_prompt = build_prompt(formatted_text, topic)
        prompt = f"{server_ctx}\n\n{base_prompt}" if server_ctx else base_prompt
        response, tokens = await self.llm.askllm(prompt)
        if tokens > 0 and hasattr(self.bot, "db_manager") and self.bot.db_manager:
            ai_cache.record_token_consumption(self.bot.db_manager, interaction.user.id, tokens)

        meta_parts = [f"{len(raw_messages)} messages"]
        if since:
            meta_parts.append(f"since {since}")
        if topic:
            meta_parts.append(f"topic: {topic}")

        view = create_v2_card_view(
            title=f"Summary — #{channel.name}",
            description=str(response),
            footer=" · ".join(meta_parts),
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SummarizeCog(bot))