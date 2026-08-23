import io
import logging
from typing import Any, List, Optional, Tuple, Union
import discord
from discord.ext import commands

from config import config
from utils.ui import COLOR_DEFAULT, create_v2_card_view

logger = logging.getLogger("dexel.logger")


class ResponseLogger:
    """Centralized logger for Discord bot application commands and AI/message triggers."""

    @staticmethod
    async def _get_channel(bot: commands.Bot) -> Optional[Union[discord.TextChannel, discord.Thread]]:
        channel_id = config.RESPONSE_LOG_CHANNEL_ID
        channel = bot.get_channel(channel_id)
        if not channel:
            try:
                channel = await bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.HTTPException, Exception) as e:
                logger.error(f"Failed to fetch response log channel ({channel_id}): {e}")
                return None
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            return channel
        return None

    @classmethod
    def _parse_interaction_command(
        cls,
        interaction: discord.Interaction,
        command: Optional[Union[discord.app_commands.Command, discord.app_commands.ContextMenu, Any]] = None,
    ) -> Tuple[str, List[dict], str]:
        """
        Extract the full command representation:
        - full_cmd_name: e.g. "ai chat", "activity graph member", "give"
        - parsed_params: list of dicts with keys (name, display_value, short_value, type)
        - full_cmd_string: reconstructed executable command string, e.g. "/ai chat prompt:hello"
        """
        data = interaction.data if isinstance(interaction.data, dict) else {}
        resolved = data.get("resolved", {})
        root_name = data.get("name", "")

        # 0. Check interaction type for components (Buttons/Selects) & Modals
        itype = getattr(interaction, "type", None)
        if itype == discord.InteractionType.component:
            custom_id = data.get("custom_id") or getattr(interaction, "custom_id", "unknown_component")
            comp_type_num = data.get("component_type", 2)
            comp_type_str = "Button" if comp_type_num == 2 else "Select Menu" if comp_type_num in (3, 5, 6, 7, 8) else "Component"
            values = data.get("values", [])
            parsed_params = []
            if values:
                parsed_params.append({
                    "name": "selected_values",
                    "display_value": ", ".join(f"`{v}`" for v in values),
                    "short_value": ", ".join(str(v) for v in values),
                    "type": "select_values",
                })
            full_cmd_str = f"[{comp_type_str}] `{custom_id}`"
            return f"[{comp_type_str}] {custom_id}", parsed_params, full_cmd_str

        if itype == discord.InteractionType.modal_submit:
            custom_id = data.get("custom_id") or "unknown_modal"
            components = data.get("components", [])
            parsed_params = []
            for row in components:
                for comp in row.get("components", []):
                    c_id = comp.get("custom_id", "field")
                    c_val = comp.get("value", "")
                    parsed_params.append({
                        "name": c_id,
                        "display_value": f"`{c_val}`",
                        "short_value": str(c_val),
                        "type": "modal_input",
                    })
            full_cmd_str = f"[Modal Submit] `{custom_id}`"
            return f"[Modal] {custom_id}", parsed_params, full_cmd_str

        # 1. Determine qualified command name from discord.py command object or interaction data
        target_cmd = getattr(interaction, "command", None) or command
        cmd_name_parts: List[str] = []
        if target_cmd:
            qualified_name = getattr(target_cmd, "qualified_name", None)
            if qualified_name:
                cmd_name_parts = qualified_name.split()
            elif getattr(target_cmd, "name", None):
                cmd_name_parts = [target_cmd.name]

        if not cmd_name_parts and root_name:
            cmd_name_parts = [root_name]

        # 2. Traverse options to extract subcommands and isolate leaf parameters
        raw_options = data.get("options", [])
        while raw_options and raw_options[0].get("type") in (1, 2):
            sub = raw_options[0]
            sub_name = sub.get("name")
            if sub_name and sub_name not in cmd_name_parts:
                cmd_name_parts.append(sub_name)
            raw_options = sub.get("options", [])

        full_cmd_name = " ".join(cmd_name_parts) if cmd_name_parts else (root_name or "unknown")

        # 3. Handle Context Menu commands
        cmd_type = getattr(interaction, "command_type", None) or data.get("type")
        if cmd_type in (
            discord.AppCommandType.user,
            discord.AppCommandType.message,
            2,
            3,
        ) or isinstance(target_cmd, discord.app_commands.ContextMenu):
            menu_name = getattr(target_cmd, "name", root_name or "Context Menu")
            target_id = data.get("target_id")
            target_type = "Message" if (cmd_type in (discord.AppCommandType.message, 3)) else "User"
            parsed_params = []
            if target_id:
                parsed_params.append({
                    "name": "target",
                    "display_value": f"{target_type} ID `{target_id}`",
                    "short_value": str(target_id),
                    "type": "target",
                })
            full_cmd_str = f"Context Menu: '{menu_name}'" + (f" on {target_type} `{target_id}`" if target_id else "")
            return f"[Context Menu] {menu_name}", parsed_params, full_cmd_str

        # 4. Parse leaf parameters with resolved mentions
        parsed_params = []
        short_param_strs = []

        for opt in raw_options:
            opt_name = opt.get("name", "unknown")
            opt_val = opt.get("value")
            opt_type = opt.get("type", 3)
            str_val = str(opt_val)

            display_val = str_val
            short_val = str_val

            # Type 6: USER / MEMBER
            if opt_type == 6:
                user_data = resolved.get("users", {}).get(str_val)
                member_data = resolved.get("members", {}).get(str_val)
                if user_data:
                    uname = (
                        (member_data.get("nick") if member_data else None)
                        or user_data.get("global_name")
                        or user_data.get("username")
                        or str_val
                    )
                    display_val = f"@{uname} (`{str_val}`)"
                    short_val = f"@{uname}"
                else:
                    display_val = f"<@{str_val}> (`{str_val}`)"
                    short_val = f"<@{str_val}>"

            # Type 7: CHANNEL
            elif opt_type == 7:
                chan_data = resolved.get("channels", {}).get(str_val)
                if chan_data and "name" in chan_data:
                    cname = chan_data["name"]
                    display_val = f"#{cname} (`{str_val}`)"
                    short_val = f"#{cname}"
                else:
                    display_val = f"<#{str_val}> (`{str_val}`)"
                    short_val = f"<#{str_val}>"

            # Type 8: ROLE
            elif opt_type == 8:
                role_data = resolved.get("roles", {}).get(str_val)
                if role_data and "name" in role_data:
                    rname = role_data["name"]
                    display_val = f"@{rname} (`{str_val}`)"
                    short_val = f"@{rname}"
                else:
                    display_val = f"<@&{str_val}> (`{str_val}`)"
                    short_val = f"<@&{str_val}>"

            # Type 11: ATTACHMENT
            elif opt_type == 11:
                att_data = resolved.get("attachments", {}).get(str_val)
                if att_data:
                    fname = att_data.get("filename", "file")
                    furl = att_data.get("url")
                    display_val = f"[{fname}]({furl})" if furl else f"`{fname}` (`{str_val}`)"
                    short_val = fname
                else:
                    display_val = f"Attachment (`{str_val}`)"
                    short_val = f"attachment:{str_val}"

            # Type 5: BOOLEAN
            elif opt_type == 5:
                display_val = f"`{bool(opt_val)}`"
                short_val = str(bool(opt_val)).lower()

            # Type 4 (INTEGER), Type 10 (NUMBER), Type 3 (STRING), etc.
            else:
                display_val = f"`{opt_val}`"
                short_val = str(opt_val)

            parsed_params.append({
                "name": opt_name,
                "display_value": display_val,
                "short_value": short_val,
                "type": opt_type,
            })
            short_param_strs.append(f"{opt_name}:{short_val}")

        if short_param_strs:
            full_cmd_string = f"/{full_cmd_name} {' '.join(short_param_strs)}"
        else:
            full_cmd_string = f"/{full_cmd_name}"

        return full_cmd_name, parsed_params, full_cmd_string

    @classmethod
    async def log_command(
        cls,
        bot: commands.Bot,
        interaction: discord.Interaction,
        command: Optional[Union[discord.app_commands.Command, discord.app_commands.ContextMenu, Any]] = None,
        error: Optional[Union[Exception, str]] = None,
    ) -> None:
        """Log a slash command or context menu execution using Components V2."""
        try:
            db = getattr(bot, "db_manager", None)
            user_total = 1
            global_total = 1
            if db:
                user_total, global_total = await db.increment_command_stats(interaction.user.id)

            log_channel = await cls._get_channel(bot)
            if not log_channel:
                return

            user = interaction.user
            guild_str = f"`{interaction.guild.name}` (`{interaction.guild.id}`)" if interaction.guild else "Direct Messages (DM)"
            guild_id_str = str(interaction.guild.id) if interaction.guild else "N/A"

            # Clean channel representation to avoid Discord cross-server "# unknown" rendering
            if interaction.channel:
                if hasattr(interaction.channel, "name"):
                    channel_str = f"#{interaction.channel.name} (`{interaction.channel.id}`)"
                elif isinstance(interaction.channel, discord.DMChannel):
                    channel_str = "Direct Messages (DM)"
                else:
                    channel_str = f"Channel ID `{interaction.channel.id}`"
            elif getattr(interaction, "channel_id", None):
                channel_str = f"Channel ID `{interaction.channel_id}`"
            else:
                channel_str = "Unknown Channel"

            # Parse command details
            full_cmd_name, parsed_params, full_cmd_string = cls._parse_interaction_command(interaction, command=command)

            is_error = error is not None

            # Command display
            cmd_display = full_cmd_string if len(full_cmd_string) <= 800 else full_cmd_string[:800] + "..."
            cmd_val = f"```\n{cmd_display}\n```"
            if len(cmd_val) > 1020:
                cmd_val = cmd_val[:1016] + "```"

            # Explicit Parameters / Arguments Field
            if parsed_params:
                params_lines = [
                    f"• **{p['name']}**: {p['display_value']}"
                    for p in parsed_params
                ]
                params_str = "\n".join(params_lines)
                if len(params_str) > 1000:
                    params_str = params_str[:990] + "..."
            else:
                params_str = "• *(No parameters passed — ran with default options)*"

            fields = [
                (
                    "👤 User Information",
                    f"• **User**: {user.mention} (`{user.name}`)\n• **ID**: `{user.id}`\n• **Account Created**: <t:{int(user.created_at.timestamp())}:R>",
                    False,
                ),
                (
                    "📍 Location Context",
                    f"• **Server**: {guild_str}\n• **Channel**: {channel_str}",
                    False,
                ),
                (
                    "⌨️ Exact Command",
                    cmd_val,
                    False,
                ),
                (
                    "⚙️ Parameters & Arguments",
                    params_str,
                    False,
                ),
            ]

            # Error details if failed
            if is_error:
                err_type = type(error).__name__ if isinstance(error, Exception) else "Error"
                err_msg = str(error) if error else "Unknown error"
                if len(err_msg) > 900:
                    err_msg = err_msg[:900] + "..."
                fields.append((
                    "⚠️ Error Details",
                    f"• **Type**: `{err_type}`\n• **Message**: `{err_msg}`",
                    False,
                ))

            # Stats Field
            fields.append((
                "📊 Usage Statistics",
                f"• **User Total Commands**: `{user_total:,}`\n• **Global Bot Total**: `{global_total:,}`",
                False,
            ))

            log_title = "Slash Command Failed" if is_error else "Slash Command Executed"
            if full_cmd_name.startswith("["):
                # Component or Modal
                prefix = full_cmd_name.split("]")[0].strip("[")
                log_title = f"{prefix} Failed" if is_error else f"{prefix} Executed"

            log_view = create_v2_card_view(
                title=log_title,
                fields=fields,
                footer=f"User ID: {user.id} • Guild ID: {guild_id_str}",
                thumbnail_url=user.display_avatar.url,
                accent_color=COLOR_DEFAULT,
            )

            await log_channel.send(view=log_view)
        except Exception as e:
            logger.error(f"Error in log_command: {e}", exc_info=True)

    @classmethod
    async def log_ai_response(
        cls,
        bot: commands.Bot,
        user: Union[discord.User, discord.Member],
        channel: Union[discord.TextChannel, discord.DMChannel, discord.GroupChannel, discord.Thread],
        guild: Optional[discord.Guild],
        prompt_text: str,
        response_text: str,
        execution_time_ms: Optional[float] = None,
    ) -> None:
        """Log an AI message response trigger using Components V2."""
        try:
            db = getattr(bot, "db_manager", None)
            user_total = 1
            global_total = 1
            if db:
                user_total, global_total = await db.increment_command_stats(user.id)

            log_channel = await cls._get_channel(bot)
            if not log_channel:
                return

            guild_str = f"`{guild.name}` (`{guild.id}`)" if guild else "Direct Messages (DM)"
            guild_id_str = str(guild.id) if guild else "N/A"

            if hasattr(channel, "name"):
                channel_str = f"#{channel.name} (`{channel.id}`)"
            elif isinstance(channel, discord.DMChannel):
                channel_str = "Direct Messages (DM)"
            elif hasattr(channel, "id"):
                channel_str = f"Channel ID `{channel.id}`"
            else:
                channel_str = "DM Channel"

            files_to_send = []

            # Prompt Field (Strictly bounded)
            if len(prompt_text) > 800:
                prompt_display = prompt_text[:800] + "...\n[Full prompt in attached file]"
                files_to_send.append(discord.File(io.BytesIO(prompt_text.encode("utf-8")), filename="user_prompt.txt"))
            else:
                prompt_display = prompt_text or "(No prompt text)"

            prompt_val = f"```\n{prompt_display}\n```"
            if len(prompt_val) > 1020:
                prompt_val = prompt_val[:1016] + "```"

            # Response Field (Strictly bounded)
            if len(response_text) > 800:
                response_display = response_text[:800] + "...\n[Full response in attached file]"
                files_to_send.append(discord.File(io.BytesIO(response_text.encode("utf-8")), filename="bot_response.txt"))
            else:
                response_display = response_text or "(No response text)"

            resp_val = f"```\n{response_display}\n```"
            if len(resp_val) > 1020:
                resp_val = resp_val[:1016] + "```"

            latency_str = f" • **Latency**: `{execution_time_ms:.0f}ms`" if execution_time_ms else ""

            fields = [
                (
                    "👤 User Information",
                    f"• **User**: {user.mention} (`{user.name}`)\n• **ID**: `{user.id}`\n• **Account Created**: <t:{int(user.created_at.timestamp())}:R>",
                    False,
                ),
                (
                    "📍 Location Context",
                    f"• **Server**: {guild_str}\n• **Channel**: {channel_str}",
                    False,
                ),
                (
                    "📥 User Input Prompt",
                    prompt_val,
                    False,
                ),
                (
                    "🤖 Bot Response",
                    resp_val,
                    False,
                ),
                (
                    "📊 Usage Statistics",
                    f"• **User Total Commands**: `{user_total:,}`\n• **Global Bot Total**: `{global_total:,}`{latency_str}",
                    False,
                ),
            ]

            log_view = create_v2_card_view(
                title="AI Response Triggered",
                fields=fields,
                footer=f"User ID: {user.id} • Guild ID: {guild_id_str}",
                thumbnail_url=user.display_avatar.url,
                accent_color=COLOR_DEFAULT,
            )

            if files_to_send:
                await log_channel.send(view=log_view, files=files_to_send)
            else:
                await log_channel.send(view=log_view)
        except Exception as e:
            logger.error(f"Error in log_ai_response: {e}", exc_info=True)
