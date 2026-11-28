import asyncio
import io
import math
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
from utils.ui import COLOR_DEFAULT, sanitize_embeds_for_send, EMOJI_REPLY, EMOJI_REPLYCONT

logger = logging.getLogger("dexel.error_logger")


class ErrorLogger:
    """Centralized asynchronous logger for bot errors, exceptions, and rate limit events."""

    _last_error_hashes: Dict[str, float] = {}
    _bot_instance: Optional[commands.Bot] = None
    _background_tasks: set = set()
    _last_channel_fetch_failure: float = 0.0
    _channel_failure_cooldown: float = 60.0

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
            return None  # no error log channel configured
        channel = b.get_channel(channel_id)
        if not channel:
            now = time.time()
            if now - cls._last_channel_fetch_failure < cls._channel_failure_cooldown:
                return None
            try:
                channel = await b.fetch_channel(channel_id)
            except (discord.NotFound, discord.HTTPException, Exception) as e:
                cls._last_channel_fetch_failure = now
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
                chosen_frame = tb_list[-1]
                for frame in reversed(tb_list):
                    if not any(x in frame.filename for x in ("site-packages", "lib/python")):
                        chosen_frame = frame
                        break
                short_file = chosen_frame.filename.replace("\\", "/").split("/")[-1]
                return f"`{short_file}:{chosen_frame.lineno}` in `{chosen_frame.name}()`"
        return None

    @staticmethod
    def _format_command_options(interaction: discord.Interaction) -> Optional[str]:
        """Formats slash command options passed by user."""
        try:
            if hasattr(interaction, "data") and isinstance(interaction.data, dict):
                options = interaction.data.get("options", [])
                if not options:
                    return None

                # Traverse past subcommands/groups to isolate leaf parameter options
                while options and isinstance(options, list) and len(options) > 0 and options[0].get("type") in (1, 2):
                    options = options[0].get("options", [])

                if not options:
                    return None

                formatted_opts = []
                for opt in options:
                    name = opt.get("name", "option")
                    raw_val = str(opt.get("value", ""))
                    if is_sensitive_key_name(name):
                        val_str = mask_secret_value(raw_val)
                    else:
                        val_str = scrub_sensitive_data(raw_val[:100])
                    formatted_opts.append(f"`{name}`: {repr(val_str)}")
                return " • ".join(formatted_opts) if formatted_opts else None
        except Exception:
            pass
        return None

    @classmethod
    def _extract_command_name(
        cls,
        interaction: Optional[discord.Interaction] = None,
        error: Optional[Union[Exception, str]] = None,
        command: Optional[Any] = None,
    ) -> Optional[str]:
        """Extract full qualified slash command name (e.g. 'ai chat', 'server banner')."""
        if command:
            qname = getattr(command, "qualified_name", getattr(command, "name", None))
            if qname:
                return qname

        if error and hasattr(error, "command") and error.command:
            qname = getattr(error.command, "qualified_name", getattr(error.command, "name", None))
            if qname:
                return qname

        if interaction:
            if hasattr(interaction, "command") and interaction.command:
                qname = getattr(interaction.command, "qualified_name", getattr(interaction.command, "name", None))
                if qname:
                    return qname
            if hasattr(interaction, "data") and isinstance(interaction.data, dict):
                data = interaction.data
                root_name = data.get("name")
                if root_name:
                    parts = [root_name]
                    opts = data.get("options", [])
                    while opts and isinstance(opts, list) and len(opts) > 0 and opts[0].get("type") in (1, 2):
                        sub_name = opts[0].get("name")
                        if sub_name:
                            parts.append(sub_name)
                        opts = opts[0].get("options", [])
                    return " ".join(parts)

        return None

    @staticmethod
    def _format_channel_permissions(channel: Any, guild: Optional[discord.Guild], bot_user: Optional[discord.ClientUser]) -> Optional[str]:
        """Summarizes bot's critical permissions in target channel."""
        try:
            if not guild or not bot_user or not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
                return None
            bot_member = getattr(guild, "me", None)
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
        severity: Optional[str] = None,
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

            # Extract full qualified command name if applicable
            extracted_cmd = cls._extract_command_name(interaction=interaction, error=error)

            # Unwrap CommandInvokeError to log the underlying cause cleanly
            target_err = error
            if isinstance(error, app_commands.CommandInvokeError):
                target_err = error.original

            # Extract user/guild/channel from interaction or message if provided
            if interaction and isinstance(interaction, discord.Interaction):
                user = user or getattr(interaction, "user", None)
                guild = guild or getattr(interaction, "guild", None)
                channel = channel or getattr(interaction, "channel", None)
                if not context:
                    context = f"Slash Command `/{extracted_cmd}`" if extracted_cmd else "Slash Command"

            if message and isinstance(message, discord.Message):
                user = user or getattr(message, "author", None)
                guild = guild or getattr(message, "guild", None)
                channel = channel or getattr(message, "channel", None)
                if not context:
                    context = f"Message in {getattr(channel, 'mention', '#channel')}"
            elif not isinstance(message, discord.Message):
                message = None

            # Infer guild from channel or member if not explicitly supplied
            if not guild:
                if channel and hasattr(channel, "guild"):
                    guild = getattr(channel, "guild", None)
                elif user and isinstance(user, discord.Member) and getattr(user, "guild", None):
                    guild = getattr(user, "guild", None)

            # Real exception class and message extraction
            if isinstance(target_err, Exception):
                err_type = type(target_err).__name__
                raw_msg = str(target_err).strip()
                err_msg = raw_msg if raw_msg else f"{err_type} (Timeout / No message provided by runtime)"
            else:
                err_type = "Error"
                err_msg = str(target_err).strip() if target_err else "No message provided"

            # Check if this is a known rate limit error
            from utils.rate_limiter import GlobalRateLimited, AIRateLimited
            if isinstance(target_err, (GlobalRateLimited, AIRateLimited, app_commands.CommandOnCooldown, discord.RateLimited)):
                is_rate_limit = True

            origin_str = cls._extract_origin(target_err)

            # Anti-spam deduplication key: fingerprint error type, message, and origin/context without user isolation
            norm_msg = (err_msg[:120] if err_msg else "no_msg")
            dedup_ctx = origin_str or context or "general"
            dedup_key = f"{err_type}:{norm_msg}:{dedup_ctx}"
            cooldown = 30.0 if "Logger:" in (context or "") else 10.0
            if cls._is_rate_limited(dedup_key, cooldown_seconds=cooldown):
                return

            # Build Embed with severity-aware titles and colors
            title_emoji = "⏳" if is_rate_limit else "🚨"
            category_title = "Rate Limit Triggered" if is_rate_limit else "Error / Exception Caught"
            embed_color = 0xFEE75C if is_rate_limit else 0xED4245

            if not is_rate_limit and severity:
                sev_lower = severity.lower()
                if sev_lower == "warning":
                    title_emoji = "⚠️"
                    category_title = "Warning / System Event"
                    embed_color = 0xFEE75C
                elif sev_lower == "critical":
                    title_emoji = "💥"
                    category_title = "Critical Failure Caught"
                    embed_color = 0x992D22

            embed = discord.Embed(
                title=f"{title_emoji} {category_title}: `{err_type}`"[:256],
                color=embed_color,
            )

            if origin_str and not is_rate_limit:
                embed.description = f"💥 **Origin:** {origin_str}"

            # 1. User Information Field
            if user:
                is_opted_out = False
                db = getattr(bot, "db_manager", None)
                if db and hasattr(db, "get_user_privacy_settings"):
                    try:
                        privacy = await db.get_user_privacy_settings(user.id)
                        is_opted_out = bool(privacy.get("telemetry_opt_out"))
                    except Exception:
                        pass

                if is_opted_out:
                    embed.add_field(
                        name="👤 User Information",
                        value=f"{EMOJI_REPLY} `[Redacted - Telemetry Opt-Out Active]`",
                        inline=False,
                    )
                else:
                    embed.set_thumbnail(url=user.display_avatar.url)
                    raw_user_lines = [
                        f"**User**: {user.mention} (`{user.name}`)",
                        f"**Display Name**: `{getattr(user, 'global_name', None) or user.display_name}`",
                        f"**ID**: `{user.id}`",
                        f"**Account Age**: <t:{int(user.created_at.timestamp())}:R>",
                    ]
                    if isinstance(user, discord.Member) and user.joined_at:
                        raw_user_lines.append(f"**Server Joined**: <t:{int(user.joined_at.timestamp())}:R>")
                        if len(user.roles) > 1:
                            top_roles = [r.mention for r in reversed(user.roles[1:])][:4]
                            raw_user_lines.append(f"**Roles**: {', '.join(top_roles)}{' ...' if len(user.roles) > 5 else ''}")
                    if getattr(user, "bot", False):
                        raw_user_lines.append("**Bot Account**: Yes 🤖")
                    user_lines = [
                        f"{EMOJI_REPLYCONT if i < len(raw_user_lines) - 1 else EMOJI_REPLY} {line}"
                        for i, line in enumerate(raw_user_lines)
                    ]
                    embed.add_field(
                        name="👤 User Information",
                        value="\n".join(user_lines)[:1024],
                        inline=False,
                    )

            # 2. Server & Channel Context
            raw_guild_lines = []
            if guild:
                raw_guild_lines.append(f"**Server**: `{guild.name}` (`{guild.id}`)")
                raw_guild_lines.append(f"**Members**: `{guild.member_count}` • **Shard ID**: `{getattr(guild, 'shard_id', 0)}`")
            elif isinstance(channel, discord.DMChannel) or (interaction and interaction.guild is None and not getattr(interaction, "guild_id", None) and getattr(interaction, "channel", None) and isinstance(interaction.channel, discord.DMChannel)):
                raw_guild_lines.append("**Server**: Direct Messages (DM)")
            elif interaction and getattr(interaction, "guild_id", None):
                raw_guild_lines.append(f"**Server**: External Guild ID `{interaction.guild_id}` (User App)")
            else:
                raw_guild_lines.append("**Server**: N/A (No Guild Context)")

            if channel:
                if hasattr(channel, "mention") and hasattr(channel, "name"):
                    raw_guild_lines.append(f"**Channel**: {channel.mention} (`#{channel.name}` • `{channel.id}`)")
                elif isinstance(channel, discord.DMChannel):
                    raw_guild_lines.append("**Channel**: Direct Messages (DM)")
                else:
                    raw_guild_lines.append(f"**Channel**: ID `{getattr(channel, 'id', 'N/A')}`")

                # Channel permissions
                bot_perms = cls._format_channel_permissions(channel, guild, b.user)
                if bot_perms:
                    raw_guild_lines.append(f"**Bot Perms**: {bot_perms}")
            else:
                raw_guild_lines.append("**Channel**: N/A")

            raw_guild_lines.append(f"**Context**: {context or 'Internal Bot Operation'}")

            guild_lines = [
                f"{EMOJI_REPLYCONT if i < len(raw_guild_lines) - 1 else EMOJI_REPLY} {line}"
                for i, line in enumerate(raw_guild_lines)
            ]
            embed.add_field(
                name="📍 Context & Location",
                value="\n".join(guild_lines)[:1024],
                inline=False,
            )

            # 3. Triggering Message / Command Details
            if message:
                raw_msg_details = []
                if message.content:
                    raw_content = message.content[:400] + ("..." if len(message.content) > 400 else "")
                    clean_content = scrub_sensitive_data(raw_content)
                    raw_msg_details.append(f"**Content**: {clean_content}")
                if message.jump_url:
                    raw_msg_details.append(f"**Jump Link**: [Go to Message]({message.jump_url})")
                if message.attachments:
                    att_list = [f"`{a.filename}` ({max(1, a.size // 1024)} KB)" for a in message.attachments[:3]]
                    raw_msg_details.append(f"**Attachments**: {', '.join(att_list)}")
                if getattr(message, "reference", None) and message.reference.message_id:
                    raw_msg_details.append(f"**Replying to Msg ID**: `{message.reference.message_id}`")

                if raw_msg_details:
                    msg_details = [
                        f"{EMOJI_REPLYCONT if i < len(raw_msg_details) - 1 else EMOJI_REPLY} {line}"
                        for i, line in enumerate(raw_msg_details)
                    ]
                    embed.add_field(
                        name="💬 Triggering Message",
                        value="\n".join(msg_details)[:1024],
                        inline=False,
                    )

            if interaction or extracted_cmd:
                raw_cmd_details = []
                if extracted_cmd:
                    raw_cmd_details.append(f"**Command**: `/{extracted_cmd}`")
                if interaction:
                    cmd_opts = cls._format_command_options(interaction)
                    if cmd_opts:
                        raw_cmd_details.append(f"**Options**: {cmd_opts}")
                    if hasattr(interaction, "id"):
                        raw_cmd_details.append(f"**Interaction ID**: `{interaction.id}`")
                if raw_cmd_details:
                    cmd_details = [
                        f"{EMOJI_REPLYCONT if i < len(raw_cmd_details) - 1 else EMOJI_REPLY} {line}"
                        for i, line in enumerate(raw_cmd_details)
                    ]
                    embed.add_field(
                        name="⚡ Slash Command Invocation",
                        value="\n".join(cmd_details)[:1024],
                        inline=False,
                    )

            # 4. Error Details
            display_err = err_msg if len(err_msg) <= 600 else err_msg[:600] + "..."
            if err_type == "Error" or display_err.startswith(f"{err_type}:"):
                err_block = display_err
            else:
                err_block = f"{err_type}: {display_err}"
            err_block = scrub_sensitive_data(err_block)
            embed.add_field(
                name="⚠️ Error Details" if not is_rate_limit else "⏳ Rate Limit Details",
                value=f"```py\n{err_block}\n```",
                inline=False,
            )

            # 5. Traceback extraction
            tb_str = ""
            exc_candidate = target_err if isinstance(target_err, Exception) else (error if isinstance(error, Exception) else None)
            if exc_candidate and exc_candidate.__traceback__:
                tb_lines = traceback.format_exception(type(exc_candidate), exc_candidate, exc_candidate.__traceback__)
                tb_str = "".join(tb_lines).strip()
            if not tb_str:
                active_tb = traceback.format_exc().strip()
                if active_tb and active_tb != "NoneType: None":
                    tb_str = active_tb
            if tb_str:
                tb_str = scrub_sensitive_data(tb_str)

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
                        f"Error Message: {scrub_sensitive_data(err_msg)}",
                        f"Command: {f'/{extracted_cmd}' if extracted_cmd else 'N/A'}",
                        f"Context: {scrub_sensitive_data(str(context))}",
                        f"User: {user} (ID: {getattr(user, 'id', 'N/A')})",
                        f"Guild: {getattr(guild, 'name', 'N/A')} (ID: {getattr(guild, 'id', 'N/A')})",
                        f"Channel: {getattr(channel, 'name', 'N/A')} (ID: {getattr(channel, 'id', 'N/A')})",
                        f"Python: {platform.python_version()} | discord.py: {discord.__version__}",
                        "-" * 60,
                        "FULL TRACEBACK:",
                        tb_str,
                    ]
                    full_log = scrub_sensitive_data("\n".join(diag_info))
                    files_to_send.append(discord.File(io.BytesIO(full_log.encode("utf-8")), filename="error_traceback.txt"))

            # 6. System & Bot Diagnostics
            lat = getattr(b, "latency", None)
            latency_ms = int(lat * 1000) if (lat is not None and not math.isnan(lat) and not math.isinf(lat)) else 0
            start_time = getattr(b, "start_time", None)
            uptime_str = f"<t:{int(start_time.timestamp())}:R>" if start_time else "N/A"
            embed.add_field(
                name="⚙️ Diagnostics & Environment",
                value=f"{EMOJI_REPLYCONT} **Ping / Latency**: `{latency_ms} ms`\n{EMOJI_REPLYCONT} **Uptime**: {uptime_str}\n{EMOJI_REPLY} **Python / d.py**: `{platform.python_version()}` / `{discord.__version__}`",
                inline=False,
            )

            # 7. Extra custom fields (respecting 25-field Discord limit)
            if extra_fields:
                for f_name, f_val, f_inline in extra_fields:
                    if len(embed.fields) >= 24:
                        break
                    embed.add_field(name=str(f_name)[:256], value=str(f_val)[:1024], inline=f_inline)

            bot_id = getattr(b.user, "id", "Dexel")
            guild_count = len(b.guilds) if hasattr(b, "guilds") else 0
            embed.set_footer(text=f"Dexel Error Monitoring System • Bot ID: {bot_id} • Guilds: {guild_count}")

            # Enforce 6,000 aggregate embed characters safely
            trimmed_list = sanitize_embeds_for_send([embed], max_total_chars=5800)
            embed_to_send = trimmed_list[0] if trimmed_list else embed

            if files_to_send:
                try:
                    await log_channel.send(embed=embed_to_send, files=files_to_send)
                except discord.Forbidden:
                    # Missing Attach Files permission in log channel: fall back to embed only
                    await log_channel.send(embed=embed_to_send)
            else:
                await log_channel.send(embed=embed_to_send)

        except discord.Forbidden as e:
            cls._last_channel_fetch_failure = time.time()
            logger.debug(f"Error logger lacks permission (403 Forbidden) to write to channel {getattr(log_channel, 'id', None)}: {e}")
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
                    f"{EMOJI_REPLYCONT} **Msg ID**: `{arg.message_id}`\n{EMOJI_REPLYCONT} **Emoji**: {arg.emoji}\n{EMOJI_REPLYCONT} **User ID**: `{arg.user_id}`\n{EMOJI_REPLY} **Channel ID**: `{arg.channel_id}`",
                    False
                ))
            elif isinstance(arg, discord.VoiceState):
                ch_name = getattr(arg.channel, "name", "None")
                extra_fields.append((
                    "Voice State Details",
                    f"{EMOJI_REPLYCONT} **Channel**: `{ch_name}`\n{EMOJI_REPLYCONT} **Muted**: `{arg.mute or arg.self_mute}`\n{EMOJI_REPLYCONT} **Deafened**: `{arg.deaf or arg.self_deaf}`\n{EMOJI_REPLY} **Streaming**: `{arg.self_stream}`",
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

    @classmethod
    async def log_modal_error(
        cls,
        bot: Optional[commands.Bot],
        interaction: discord.Interaction,
        modal: discord.ui.Modal,
        error: Exception,
    ) -> None:
        """Formats modal inputs and captures modal submission errors with rich context."""
        b = bot or getattr(interaction, "client", None) or cls._bot_instance
        extra_fields: List[Tuple[str, str, bool]] = []
        try:
            input_lines = []
            for child in getattr(modal, "children", []):
                underlying = getattr(child, "_underlying", None)
                label = getattr(underlying, "label", None) or getattr(child, "label", getattr(child, "custom_id", "Input"))
                raw_val = str(getattr(child, "value", "") or "")
                if is_sensitive_key_name(label):
                    val_str = mask_secret_value(raw_val)
                else:
                    val_str = scrub_sensitive_data(raw_val[:200])
                input_lines.append(f"• **{label}**: `{val_str}`" if val_str else f"• **{label}**: *(empty)*")
            if input_lines:
                extra_fields.append(("📝 Modal Input Fields", "\n".join(input_lines)[:1024], False))
        except Exception:
            pass

        modal_title = getattr(modal, "title", "Modal")
        await cls.log_error(
            bot=b,
            error=error,
            interaction=interaction,
            context=f"Modal Submission: `{modal.__class__.__name__}` ('{modal_title}')",
            extra_fields=extra_fields if extra_fields else None,
        )

    @classmethod
    async def log_api_error(
        cls,
        bot: Optional[commands.Bot],
        request: Any,
        error: Union[Exception, str],
        payload: Optional[Any] = None,
        severity: str = "error",
    ) -> None:
        """Formats API request headers, path, method, client IP, and payload for HTTP 5xx errors."""
        b = bot or cls._bot_instance
        extra_fields: List[Tuple[str, str, bool]] = []
        method = "HTTP"
        path = "/"
        try:
            method = getattr(request, "method", "HTTP")
            raw_path = getattr(getattr(request, "rel_url", None), "raw_path", getattr(request, "path", "/"))
            query_str = getattr(request, "query_string", "")
            full_path = f"{raw_path}?{query_str}" if query_str else raw_path
            path = full_path
            req_id = request.get("request_id", "N/A") if hasattr(request, "get") else "N/A"

            headers = getattr(request, "headers", {})
            remote = getattr(request, "remote", "unknown")
            client_ip = headers.get("CF-Connecting-IP") or headers.get("X-Forwarded-For", "").split(",")[0].strip() or remote
            user_agent = headers.get("User-Agent", "Unknown")[:120]
            country = headers.get("CF-IPCountry", "N/A")

            req_details = [
                f"{EMOJI_REPLYCONT} **Route**: `{method} {full_path[:200]}`",
                f"{EMOJI_REPLYCONT} **Request ID**: `{req_id}`",
                f"{EMOJI_REPLYCONT} **Client IP**: `{client_ip}` (Country: `{country}`)",
                f"{EMOJI_REPLY} **User-Agent**: `{scrub_sensitive_data(user_agent)}`",
            ]
            extra_fields.append(("🌐 HTTP Request Telemetry", "\n".join(req_details)[:1024], False))

            if payload is not None:
                clean_payload = scrub_sensitive_data(str(payload)[:600])
                extra_fields.append(("📦 Request Payload Snippet", f"```json\n{clean_payload}\n```"[:1024], False))
        except Exception:
            pass

        context = f"API Route: `{method} {path}`"
        await cls.log_error(
            bot=b,
            error=error,
            context=context,
            extra_fields=extra_fields if extra_fields else None,
            severity=severity,
        )

    @classmethod
    def bind_loop_error_handler(
        cls,
        loop: Any,
        name: str,
        bot: commands.Bot,
        restart: bool = True,
        backoff_seconds: float = 60.0,
    ) -> None:
        """
        Binds an automatic error and auto-recovery handler to a discord.ext.tasks.Loop
        to prevent silent task death.
        """
        from discord.ext import tasks
        if not isinstance(loop, tasks.Loop):
            return

        # Only bind if no custom error handler is already registered
        orig_error = getattr(loop, "_error", None)
        is_default = orig_error is None or getattr(orig_error, "__qualname__", "").startswith("Loop._error")

        if not is_default:
            return

        async def default_loop_error_handler(*args: Any) -> None:
            exc: Exception = args[-1] if args else RuntimeError("Unknown loop error")
            logger.error(f"Background task loop '{name}' encountered an unhandled exception: {exc}", exc_info=exc)

            interval_desc = []
            if getattr(loop, "seconds", None):
                interval_desc.append(f"{loop.seconds}s")
            if getattr(loop, "minutes", None):
                interval_desc.append(f"{loop.minutes}m")
            if getattr(loop, "hours", None):
                interval_desc.append(f"{loop.hours}h")
            interval_str = ", ".join(interval_desc) or "N/A"

            extra_fields = [
                (
                    "🔄 Loop State",
                    f"{EMOJI_REPLYCONT} **Task Name**: `{name}`\n"
                    f"{EMOJI_REPLYCONT} **Iteration**: `#{getattr(loop, 'current_loop', 0)}`\n"
                    f"{EMOJI_REPLYCONT} **Configured Interval**: `{interval_str}`\n"
                    f"{EMOJI_REPLY} **Auto-Restart**: `{'Scheduled in ' + str(int(backoff_seconds)) + 's' if restart else 'Disabled'}`",
                    False,
                )
            ]

            await cls.log_error(
                bot=bot,
                error=exc,
                context=f"Background Loop: `{name}`",
                extra_fields=extra_fields,
                severity="critical",
            )

            if restart:
                async def _restart_worker() -> None:
                    try:
                        await asyncio.sleep(backoff_seconds)
                        if not loop.is_running() and not getattr(bot, "is_closed", lambda: False)():
                            logger.info(f"Auto-restarting background task loop '{name}'...")
                            loop.restart()
                    except Exception as r_err:
                        logger.error(f"Failed to auto-restart loop '{name}': {r_err}")

                task = asyncio.create_task(_restart_worker())
                cls._background_tasks.add(task)
                task.add_done_callback(cls._background_tasks.discard)

        loop._error = default_loop_error_handler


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
                if not b or getattr(b, "is_closed", lambda: False)():
                    return

                err_msg = record.getMessage()
                # Exclude logging loop recursion and events already handled by on_app_command_error or log_event_error
                if (
                    "Failed to deliver error to error log channel" in err_msg
                    or "Failed to fetch error log channel" in err_msg
                    or "Failed to fetch response log channel" in err_msg
                    or "Unhandled exception in listener" in err_msg
                    or "Unhandled error in command" in err_msg
                    or "Unhandled UI exception" in err_msg
                    or "TrackException" in err_msg
                    or "TrackException" in record.name
                ):
                    return

                # Check if an exception was provided or is active in the current stack
                exc_info = record.exc_info
                if not exc_info or not exc_info[1]:
                    curr_exc = sys.exc_info()
                    if curr_exc and curr_exc[1] is not None:
                        exc_info = curr_exc

                exc_obj = exc_info[1] if (exc_info and exc_info[1] is not None) else None

                if exc_obj is not None:
                    error_to_log = exc_obj
                    if err_msg and err_msg != str(exc_obj):
                        context = f"{err_msg}\n• **Caller**: `{record.filename}:{record.lineno}` in `{record.funcName}()`"
                    else:
                        context = f"Logger: `{record.name}` ({record.filename}:{record.lineno})"
                else:
                    error_to_log = err_msg
                    context = f"Logger: `{record.name}` ({record.filename}:{record.lineno})"

                task = loop.create_task(
                    ErrorLogger.log_error(
                        bot=b,
                        error=error_to_log,
                        context=context,
                        guild=getattr(record, "guild", None),
                        channel=getattr(record, "channel", None),
                        user=getattr(record, "user", None),
                        interaction=getattr(record, "interaction", None) if isinstance(getattr(record, "interaction", None), discord.Interaction) else None,
                        message=getattr(record, "discord_message", None) if hasattr(record, "discord_message") else (record.message if isinstance(getattr(record, "message", None), discord.Message) else None),
                    )
                )
                ErrorLogger._background_tasks.add(task)
                task.add_done_callback(ErrorLogger._background_tasks.discard)
        except Exception:
            self.handleError(record)
