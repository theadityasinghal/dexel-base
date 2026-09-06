import io
import sys
import time
import logging
import traceback
import platform
from typing import Any, List, Optional, Tuple, Union, Dict
import discord
from discord import app_commands
from discord.ext import commands

from config import config
from utils.crypto import scrub_sensitive_data, mask_secret_value, is_sensitive_key_name
from utils.ui import COLOR_DEFAULT

logger = logging.getLogger("dexel.error_logger")


class ErrorLogger:
    """Centralized asynchronous logger for bot errors, exceptions, and rate limit events."""

    _last_error_hashes: Dict[str, float] = {}
    _bot_instance: Optional[commands.Bot] = None

    @classmethod
    def set_bot(cls, bot: commands.Bot) -> None:
        cls._bot_instance = bot

    @classmethod
    async def _get_channel(cls, bot: Optional[commands.Bot] = None) -> Optional[Union[discord.TextChannel, discord.Thread]]:
        b = bot or cls._bot_instance
        if not b:
            return None
        channel_id = getattr(config, "ERROR_LOG_CHANNEL_ID", 0)
        if not channel_id:
            return None
        channel = b.get_channel(channel_id)
        if not channel:
            try:
                channel = await b.fetch_channel(channel_id)
            except (discord.NotFound, discord.HTTPException, Exception) as e:
                logger.error(f"Failed to fetch error log channel ({channel_id}): {e}")
                return None
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            return channel
        return None

    @classmethod
    def _is_rate_limited(cls, error_key: str, cooldown_seconds: float = 3.0) -> bool:
        """Throttles duplicate identical errors to avoid spamming the channel."""
        now = time.time()
        last_time = cls._last_error_hashes.get(error_key, 0.0)
        if now - last_time < cooldown_seconds:
            return True
        cls._last_error_hashes[error_key] = now
        # Periodic cleanup
        if len(cls._last_error_hashes) > 500:
            cls._last_error_hashes = {k: v for k, v in cls._last_error_hashes.items() if now - v < 60.0}
        return False

    @staticmethod
    def _extract_origin(error: Any) -> Optional[str]:
        """Extracts origin file, line, and function from exception traceback if available."""
        if isinstance(error, Exception) and error.__traceback__:
            tb_list = traceback.extract_tb(error.__traceback__)
            if tb_list:
                last_frame = tb_list[-1]
                short_file = last_frame.filename.split("/")[-1]
                return f"`{short_file}:{last_frame.lineno}` in `{last_frame.name}()`"
        return None

    @staticmethod
    def _format_command_options(interaction: discord.Interaction) -> Optional[str]:
        """Formats slash command options passed by user."""
        try:
            if hasattr(interaction, "data") and interaction.data:
                options = interaction.data.get("options", [])
                if not options:
                    return None
                formatted_opts = []
                for opt in options:
                    name = opt.get("name", "option")
                    value = opt.get("value", "")
                    if "options" in opt:
                        sub_opts = [f"{o.get('name')}={repr(o.get('value'))}" for o in opt.get("options", [])]
                        formatted_opts.append(f"`{name}` ({', '.join(sub_opts)})")
                    else:
                        formatted_opts.append(f"`{name}`: {repr(str(value)[:100])}")
                return " • ".join(formatted_opts) if formatted_opts else None
        except Exception:
            pass
        return None

    @staticmethod
    def _format_channel_permissions(channel: Any, guild: Optional[discord.Guild], bot_user: Optional[discord.ClientUser]) -> Optional[str]:
        """Summarizes bot's critical permissions in target channel."""
        try:
            if not guild or not bot_user or not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
                return None
            bot_member = guild.get_member(bot_user.id) or getattr(guild, "me", None)
            if not bot_member:
                return None
            perms = channel.permissions_for(bot_member)
            flags = []
            flags.append(f"Send: {'✅' if perms.send_messages else '❌'}")
            flags.append(f"Embeds: {'✅' if perms.embed_links else '❌'}")
            flags.append(f"Files: {'✅' if perms.attach_files else '❌'}")
            flags.append(f"Manage: {'✅' if perms.manage_messages else '❌'}")
            if perms.administrator:
                flags.append("Admin: 👑")
            return " | ".join(flags)
        except Exception:
            return None

    @classmethod
    async def log_error(
        cls,
        bot: Optional[commands.Bot] = None,
        error: Optional[Union[Exception, str]] = None,
        interaction: Optional[discord.Interaction] = None,
        message: Optional[discord.Message] = None,
        context: Optional[str] = None,
        user: Optional[Union[discord.User, discord.Member]] = None,
        channel: Optional[Any] = None,
        guild: Optional[discord.Guild] = None,
        extra_fields: Optional[List[Tuple[str, str, bool]]] = None,
        is_rate_limit: bool = False,
    ) -> None:
        """
        Log any error or rate limit to the designated error channel.
        Captures rich context including user, guild, channel permissions, message content, command options, and stack trace.
        """
        b = bot or cls._bot_instance
        if not b:
            return

        try:
            log_channel = await cls._get_channel(b)
            if not log_channel:
                return

            # Extract user/guild/channel from interaction or message if provided
            if interaction:
                user = user or interaction.user
                guild = guild or interaction.guild
                channel = channel or interaction.channel
                if not context:
                    cmd_name = getattr(interaction.command, "qualified_name", getattr(interaction.command, "name", "Slash Command"))
                    context = f"Slash Command `/{cmd_name}`"

            if message:
                user = user or message.author
                guild = guild or message.guild
                channel = channel or message.channel
                if not context:
                    context = f"Message in {getattr(channel, 'mention', '#channel')}"

            # Real exception class and message extraction
            err_type = type(error).__name__ if isinstance(error, Exception) else "Error"
            err_msg = str(error) if error else "No message provided"

            # Check if this is a known rate limit error
            from utils.rate_limiter import GlobalRateLimited, AIRateLimited
            if isinstance(error, (GlobalRateLimited, AIRateLimited, app_commands.CommandOnCooldown, discord.RateLimited)):
                is_rate_limit = True

            # Anti-spam deduplication key
            dedup_key = f"{err_type}:{err_msg}:{context}:{getattr(user, 'id', 0)}"
            if cls._is_rate_limited(dedup_key, cooldown_seconds=2.5):
                return

            # Build Embed
            title_emoji = "⏳" if is_rate_limit else "🚨"
            category_title = "Rate Limit Triggered" if is_rate_limit else "Error / Exception Caught"
            embed = discord.Embed(
                title=f"{title_emoji} {category_title}: `{err_type}`",
                color=0xFEE75C if is_rate_limit else 0xED4245,
            )

            origin_str = cls._extract_origin(error)
            if origin_str and not is_rate_limit:
                embed.description = f"💥 **Origin:** {origin_str}"

            # 1. User Information Field
            if user:
                embed.set_thumbnail(url=user.display_avatar.url)
                user_lines = [
                    f"• **User**: {user.mention} (`{user.name}`)",
                    f"• **Display Name**: `{getattr(user, 'global_name', None) or user.display_name}`",
                    f"• **ID**: `{user.id}`",
                    f"• **Account Age**: <t:{int(user.created_at.timestamp())}:R>",
                ]
                if isinstance(user, discord.Member) and user.joined_at:
                    user_lines.append(f"• **Server Joined**: <t:{int(user.joined_at.timestamp())}:R>")
                    if len(user.roles) > 1:
                        top_roles = [r.mention for r in reversed(user.roles[1:])][:4]
                        user_lines.append(f"• **Roles**: {', '.join(top_roles)}{' ...' if len(user.roles) > 5 else ''}")
                if getattr(user, "bot", False):
                    user_lines.append("• **Bot Account**: Yes 🤖")
                embed.add_field(
                    name="👤 User Information",
                    value="\n".join(user_lines)[:1024],
                    inline=False,
                )

            # 2. Server & Channel Context
            guild_lines = []
            if guild:
                guild_lines.append(f"• **Server**: `{guild.name}` (`{guild.id}`)")
                guild_lines.append(f"• **Members**: `{guild.member_count}` • **Shard ID**: `{getattr(guild, 'shard_id', 0)}`")
            else:
                guild_lines.append("• **Server**: Direct Messages (DM) / N/A")

            if channel:
                if hasattr(channel, "mention") and hasattr(channel, "name"):
                    guild_lines.append(f"• **Channel**: {channel.mention} (`#{channel.name}` • `{channel.id}`)")
                elif isinstance(channel, discord.DMChannel):
                    guild_lines.append("• **Channel**: Direct Messages (DM)")
                else:
                    guild_lines.append(f"• **Channel**: ID `{getattr(channel, 'id', 'N/A')}`")

                # Channel permissions
                bot_perms = cls._format_channel_permissions(channel, guild, b.user)
                if bot_perms:
                    guild_lines.append(f"• **Bot Perms**: {bot_perms}")
            else:
                guild_lines.append("• **Channel**: N/A")

            guild_lines.append(f"• **Context**: {context or 'Internal Bot Operation'}")

            embed.add_field(
                name="📍 Context & Location",
                value="\n".join(guild_lines)[:1024],
                inline=False,
            )

            # 3. Triggering Message / Command Details
            if message:
                msg_details = []
                if message.content:
                    clean_content = message.content[:400] + ("..." if len(message.content) > 400 else "")
                    msg_details.append(f"• **Content**: {clean_content}")
                if message.jump_url:
                    msg_details.append(f"• **Jump Link**: [Go to Message]({message.jump_url})")
                if message.attachments:
                    att_list = [f"`{a.filename}` ({max(1, a.size // 1024)} KB)" for a in message.attachments[:3]]
                    msg_details.append(f"• **Attachments**: {', '.join(att_list)}")
                if getattr(message, "reference", None) and message.reference.message_id:
                    msg_details.append(f"• **Replying to Msg ID**: `{message.reference.message_id}`")

                if msg_details:
                    embed.add_field(
                        name="💬 Triggering Message",
                        value="\n".join(msg_details)[:1024],
                        inline=False,
                    )

            if interaction:
                cmd_opts = cls._format_command_options(interaction)
                cmd_details = []
                if hasattr(interaction, "command") and interaction.command:
                    cmd_details.append(f"• **Command**: `/{interaction.command.qualified_name}`")
                if cmd_opts:
                    cmd_details.append(f"• **Options**: {cmd_opts}")
                if hasattr(interaction, "id"):
                    cmd_details.append(f"• **Interaction ID**: `{interaction.id}`")
                if cmd_details:
                    embed.add_field(
                        name="⚡ Slash Command Invocation",
                        value="\n".join(cmd_details)[:1024],
                        inline=False,
                    )

            # 4. Error Details
            display_err = err_msg if len(err_msg) <= 600 else err_msg[:600] + "..."
            embed.add_field(
                name="⚠️ Error Details" if not is_rate_limit else "⏳ Rate Limit Details",
                value=f"```py\n{err_type}: {display_err}\n```",
                inline=False,
            )

            # 5. Traceback extraction
            tb_str = ""
            if isinstance(error, Exception):
                tb_lines = traceback.format_exception(type(error), error, error.__traceback__)
                tb_str = "".join(tb_lines).strip()
            if not tb_str:
                active_tb = traceback.format_exc().strip()
                if active_tb and active_tb != "NoneType: None":
                    tb_str = active_tb

            files_to_send: List[discord.File] = []
            if tb_str and not is_rate_limit:
                if len(tb_str) <= 900:
                    embed.add_field(
                        name="📜 Traceback",
                        value=f"```py\n{tb_str}\n```",
                        inline=False,
                    )
                else:
                    # Show the most relevant tail frames in the embed
                    lines = tb_str.splitlines()
                    tail_tb = "\n".join(lines[-14:])
                    if len(tail_tb) > 800:
                        tail_tb = tail_tb[-800:]
                    embed.add_field(
                        name="📜 Traceback (Tail)",
                        value=f"```py\n{tail_tb}\n```\n*(Full stack trace attached below)*",
                        inline=False,
                    )
                    # Create diagnostic dump file
                    diag_info = [
                        f"Dexel Error Diagnostics Dump",
                        f"Timestamp: {discord.utils.utcnow().isoformat()}",
                        f"Error Type: {err_type}",
                        f"Error Message: {err_msg}",
                        f"Context: {context}",
                        f"User: {user} (ID: {getattr(user, 'id', 'N/A')})",
                        f"Guild: {getattr(guild, 'name', 'N/A')} (ID: {getattr(guild, 'id', 'N/A')})",
                        f"Channel: {getattr(channel, 'name', 'N/A')} (ID: {getattr(channel, 'id', 'N/A')})",
                        f"Python: {platform.python_version()} | discord.py: {discord.__version__}",
                        "-" * 60,
                        "FULL TRACEBACK:",
                        tb_str,
                    ]
                    full_log = "\n".join(diag_info)
                    files_to_send.append(discord.File(io.BytesIO(full_log.encode("utf-8")), filename="error_traceback.txt"))

            # 6. System & Bot Diagnostics
            latency_ms = int((b.latency or 0) * 1000) if hasattr(b, "latency") else 0
            start_time = getattr(b, "start_time", None)
            uptime_str = f"<t:{int(start_time.timestamp())}:R>" if start_time else "N/A"
            embed.add_field(
                name="⚙️ Diagnostics & Environment",
                value=f"• **Ping / Latency**: `{latency_ms} ms`\n• **Uptime**: {uptime_str}\n• **Python / d.py**: `{platform.python_version()}` / `{discord.__version__}`",
                inline=False,
            )

            # 7. Extra custom fields
            if extra_fields:
                for f_name, f_val, f_inline in extra_fields:
                    embed.add_field(name=str(f_name)[:256], value=str(f_val)[:1024], inline=f_inline)

            bot_id = getattr(b.user, "id", "Dexel")
            guild_count = len(b.guilds) if hasattr(b, "guilds") else 0
            embed.set_footer(text=f"Dexel Error Monitoring System • Bot ID: {bot_id} • Guilds: {guild_count}")

            if files_to_send:
                await log_channel.send(embed=embed, files=files_to_send)
            else:
                await log_channel.send(embed=embed)

        except Exception as e:
            logger.error(f"Failed to deliver error to error log channel: {e}")

    @classmethod
    async def log_exception(
        cls,
        bot: Optional[commands.Bot],
        error: Exception,
        context: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """Direct helper to log an exception from a try/except block."""
        await cls.log_error(bot=bot, error=error, context=context, **kwargs)

    @classmethod
    async def log_event_error(cls, bot: commands.Bot, event_method: str, *args: Any, **kwargs: Any) -> None:
        """Captures unhandled listener exceptions from bot.on_error and auto-extracts Discord objects."""
        exc_info = sys.exc_info()
        real_exc = exc_info[1] if (exc_info and exc_info[1]) else None

        extracted_message: Optional[discord.Message] = None
        extracted_interaction: Optional[discord.Interaction] = None
        extracted_user: Optional[Union[discord.User, discord.Member]] = None
        extracted_guild: Optional[discord.Guild] = None
        extracted_channel: Optional[Any] = None
        extra_fields: List[Tuple[str, str, bool]] = []

        all_args = list(args) + list(kwargs.values())
        for arg in all_args:
            if isinstance(arg, discord.Message) and not extracted_message:
                extracted_message = arg
                if not extracted_user:
                    extracted_user = arg.author
                if not extracted_guild:
                    extracted_guild = arg.guild
                if not extracted_channel:
                    extracted_channel = arg.channel
            elif isinstance(arg, discord.Interaction) and not extracted_interaction:
                extracted_interaction = arg
                if not extracted_user:
                    extracted_user = arg.user
                if not extracted_guild:
                    extracted_guild = arg.guild
                if not extracted_channel:
                    extracted_channel = arg.channel
            elif isinstance(arg, (discord.Member, discord.User)) and not extracted_user:
                extracted_user = arg
            elif isinstance(arg, discord.Guild) and not extracted_guild:
                extracted_guild = arg
            elif isinstance(arg, (discord.abc.GuildChannel, discord.Thread, discord.DMChannel)) and not extracted_channel:
                extracted_channel = arg
            elif isinstance(arg, discord.RawReactionActionEvent):
                extra_fields.append((
                    "Reaction Payload",
                    f"• **Msg ID**: `{arg.message_id}`\n• **Emoji**: {arg.emoji}\n• **User ID**: `{arg.user_id}`\n• **Channel ID**: `{arg.channel_id}`",
                    False
                ))
            elif isinstance(arg, discord.VoiceState):
                ch_name = getattr(arg.channel, "name", "None")
                extra_fields.append((
                    "Voice State Details",
                    f"• **Channel**: `{ch_name}`\n• **Muted**: `{arg.mute or arg.self_mute}`\n• **Deafened**: `{arg.deaf or arg.self_deaf}`\n• **Streaming**: `{arg.self_stream}`",
                    False
                ))

        context = f"Discord Event: `{event_method}`"
        error_to_log = real_exc or f"Unhandled exception in {event_method}"

        await cls.log_error(
            bot=bot,
            error=error_to_log,
            interaction=extracted_interaction,
            message=extracted_message,
            user=extracted_user,
            guild=extracted_guild,
            channel=extracted_channel,
            context=context,
            extra_fields=extra_fields if extra_fields else None,
        )


class DiscordErrorLoggingHandler(logging.Handler):
    """
    Standard library logging handler that automatically intercepts logger.error
    and logger.critical messages across the entire codebase and dispatches them to Discord.
    """

    def __init__(self, bot: Optional[commands.Bot] = None):
        super().__init__(level=logging.ERROR)
        self.bot = bot

    def emit(self, record: logging.LogRecord) -> None:
        try:
            import asyncio
            loop = None
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                pass

            if loop and loop.is_running():
                b = self.bot or ErrorLogger._bot_instance
                if not b:
                    return

                err_msg = record.getMessage()
                # Exclude logging loop recursion and events already handled by log_event_error
                if (
                    "Failed to deliver error to error log channel" in err_msg
                    or "Failed to fetch error log channel" in err_msg
                    or "Unhandled exception in listener" in err_msg
                ):
                    return

                context = f"Logger: `{record.name}` ({record.filename}:{record.lineno})"
                exc = record.exc_info[1] if record.exc_info else err_msg

                loop.create_task(
                    ErrorLogger.log_error(
                        bot=b,
                        error=exc,
                        context=context,
                    )
                )
        except Exception:
            self.handleError(record)
