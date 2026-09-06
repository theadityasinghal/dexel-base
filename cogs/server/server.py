from typing import Optional, Any, Dict, List
import discord
from discord import app_commands
from discord.ext import commands
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.rules_helper import RulesManagementView
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_view,
    create_v2_card_container,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)


class ServerInfoModal(discord.ui.Modal, title="Configure Server Info"):
    """Modal for administrators to set or edit server information."""

    server_info_input = discord.ui.TextInput(
        label="Server Information & Description",
        style=discord.TextStyle.paragraph,
        placeholder="Enter key info, community description, background, or context about this server...",
        max_length=2000,
        required=False,
    )

    def __init__(self, bot: commands.Bot, current_info: str = ""):
        super().__init__()
        self.bot = bot
        if current_info:
            self.server_info_input.default = current_info

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild_id or not interaction.guild:
            await interaction.response.send_message("This action must be performed in a server.", ephemeral=True)
            return

        if hasattr(self.bot, "get_db"):
            db = await self.bot.get_db()
        else:
            db = getattr(self.bot, "db_manager", None)
            if not db and getattr(self.bot, "supabase_db", None):
                from utils.db import DatabaseManager
                db = DatabaseManager(self.bot.supabase_db)

        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        new_info = self.server_info_input.value.strip()
        await db.set_server_info(interaction.guild_id, new_info, interaction.user.id)

        cog = self.bot.get_cog("ServerCommands")
        if cog and hasattr(cog, "build_server_layout_view") and interaction.guild:
            view = await cog.build_server_layout_view(interaction.guild, user_id=interaction.user.id)
            await interaction.response.send_message("Server information updated successfully.", ephemeral=True)
            try:
                if getattr(interaction, "message", None):
                    await interaction.message.edit(view=view)
            except discord.HTTPException:
                pass
        else:
            await interaction.response.send_message("Server information updated successfully.", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.server").error(f"Error in ServerInfoModal: {error}", exc_info=error)
        try:
            err_view = create_v2_card_view(
                title="Configuration Error",
                description="An error occurred while saving server information. Please try again.",
                accent_color=COLOR_DEFAULT,
            )
            if not interaction.response.is_done():
                await interaction.response.send_message(view=err_view, ephemeral=True)
            else:
                await interaction.followup.send(view=err_view, ephemeral=True)
        except Exception:
            pass


class ServerSubsystemSelect(discord.ui.Select):
    """Dropdown menu for jumping to and configuring any server-level subsystem."""

    def __init__(self, parent_view: "ServerLayoutView"):
        self.parent_view = parent_view
        options = [
            discord.SelectOption(
                label="Server Rules",
                value="rules",
                description="Configure shared community rules & guidelines",
                emoji="📜",
            ),
            discord.SelectOption(
                label="Custom Server Info",
                value="info",
                description="Set custom server description for bot context",
                emoji="ℹ️",
            ),
            discord.SelectOption(
                label="Toggle Voice Transcribe",
                value="transcribe",
                description="Enable or disable automated voice note transcription",
                emoji="🎙️",
            ),
            discord.SelectOption(
                label="AutoLog Audit System",
                value="autolog",
                description="Manage logging channels for joins, edits, deletes & mod actions",
                emoji="🛡️",
            ),
            discord.SelectOption(
                label="AI Assistant Studio",
                value="ai",
                description="Configure dedicated AI response channel, BYOK providers & rules",
                emoji="🧠",
            ),
            discord.SelectOption(
                label="Support Tickets",
                value="tickets",
                description="Manage ticket panels, resolution categories & AI summaries",
                emoji="🎫",
            ),
            discord.SelectOption(
                label="Greetings & Gate",
                value="greetings",
                description="Configure rich welcome/leave cards & DM notices",
                emoji="👋",
            ),
            discord.SelectOption(
                label="Invite Tracker",
                value="invites",
                description="Manage recruiter leaderboards, graphs & milestone roles",
                emoji="📈",
            ),
            discord.SelectOption(
                label="Activity & Role Tiers",
                value="activity",
                description="Configure XP multipliers, activity tiers & leaderboard tracking",
                emoji="📊",
            ),
        ]
        super().__init__(
            placeholder="Configure Server Subsystems & Settings...",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
            custom_id="server_subsystem_select",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not isinstance(interaction.user, discord.Member) or not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        perms = interaction.user.guild_permissions
        if not perms.manage_guild and not perms.administrator:
            await interaction.response.send_message(
                "You must have Manage Server or Administrator permission to configure server subsystems.",
                ephemeral=True,
            )
            return

        selected = self.values[0]
        bot = self.parent_view.bot
        guild = interaction.guild
        db = await self.parent_view.get_db()

        if selected == "rules":
            rules_view = RulesManagementView(
                bot=bot,
                guild=guild,
                user_id=interaction.user.id,
                current_rules=self.parent_view.current_rules,
                parent_view=self.parent_view,
            )
            await interaction.response.edit_message(view=rules_view)

        elif selected == "info":
            modal = ServerInfoModal(bot, current_info=self.parent_view.current_info)
            await interaction.response.send_modal(modal)

        elif selected == "transcribe":
            if not db:
                await interaction.response.send_message("Database service unavailable.", ephemeral=True)
                return
            self.parent_view.transcribe_enabled = not self.parent_view.transcribe_enabled
            await db.set_guild_transcribe_setting(guild.id, self.parent_view.transcribe_enabled)
            cog = bot.get_cog("ServerCommands")
            if cog and hasattr(cog, "build_server_layout_view"):
                view = await cog.build_server_layout_view(guild, user_id=interaction.user.id)
                await interaction.response.edit_message(view=view)
            else:
                self.parent_view._build_layout()
                await interaction.response.edit_message(view=self.parent_view)

        elif selected == "autolog":
            try:
                from cogs.moderation.autolog_ui import AutoLogDashboardView
                alog_cfg = await db.get_autolog_config(guild.id) if db else {}
                dashboard = AutoLogDashboardView(bot, interaction.user.id, guild, alog_cfg)
                await interaction.response.edit_message(view=dashboard)
            except Exception as e:
                await interaction.response.send_message(f"Failed to load AutoLog dashboard: {e}", ephemeral=True)

        elif selected == "ai":
            try:
                from cogs.ai.ai_ui import AISetupDashboardView
                ai_cfg = await db.get_ai_config(guild.id) if db else {}
                rules_text = await db.get_server_rules(guild.id) if db else ""
                info_text = await db.get_server_info_text(guild.id) if db else ""
                faqs = await db.get_ticket_faqs(guild.id) if db else []
                usage_info = await db.get_daily_token_usage(interaction.user.id) if db else {}
                ai_view = AISetupDashboardView(
                    bot=bot,
                    guild=guild,
                    db=db,
                    author_id=interaction.user.id,
                    ai_config=ai_cfg,
                    usage_info=usage_info,
                    about_text=info_text,
                    rules_text=rules_text,
                    faqs=faqs,
                )
                await interaction.response.edit_message(view=ai_view)
            except Exception as e:
                await interaction.response.send_message(f"Failed to load AI Setup dashboard: {e}", ephemeral=True)

        elif selected == "tickets":
            try:
                from cogs.utility.tickets import TicketDashboardView, Tickets, TicketSetupWizard
                cfg_row = await db.get_ticket_config(guild.id) if db else None
                if cfg_row:
                    ticket_view = TicketDashboardView(bot, interaction.user, guild, cfg_row)
                    await interaction.response.edit_message(view=ticket_view)
                else:
                    wizard = TicketSetupWizard(bot, interaction.user, guild)
                    await interaction.response.edit_message(view=wizard)
            except Exception as e:
                await interaction.response.send_message(f"Failed to load Tickets configuration: {e}", ephemeral=True)

        elif selected == "greetings":
            try:
                from cogs.server.greetings_ui import GreetingMainDashboardView
                greet_cfg = await db.get_greetings_config(guild.id) if db else {}
                greet_view = GreetingMainDashboardView(bot, interaction.user.id, guild, greet_cfg)
                await interaction.response.edit_message(view=greet_view)
            except Exception as e:
                await interaction.response.send_message(f"Failed to load Greetings dashboard: {e}", ephemeral=True)

        elif selected == "invites":
            try:
                from cogs.server.invites import InviteConfigDashboardView
                invite_view = InviteConfigDashboardView(bot, interaction.user.id, guild)
                await invite_view.build_layout()
                await interaction.response.edit_message(view=invite_view)
            except Exception as e:
                await interaction.response.send_message(f"Failed to load Invite Config dashboard: {e}", ephemeral=True)

        elif selected == "activity":
            try:
                from cogs.server.activity import ActivityConfigDashboardView
                act_view = ActivityConfigDashboardView(bot, interaction.user.id, guild)
                await interaction.response.edit_message(view=act_view)
            except Exception as e:
                await interaction.response.send_message(f"Failed to load Activity dashboard: {e}", ephemeral=True)


class ServerLayoutView(ModernV2LayoutView):
    """Components V2 LayoutView containing server stats, configurations, and interactive subsystem controls inside the card."""

    def __init__(
        self,
        bot: commands.Bot,
        guild: discord.Guild,
        current_info: str = "",
        current_rules: str = "",
        transcribe_enabled: bool = True,
        user_id: Optional[int] = None,
        subsystems_data: Optional[Dict[str, Any]] = None,
        timeout: float = 600.0,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.current_info = current_info
        self.current_rules = current_rules
        self.transcribe_enabled = transcribe_enabled
        self.user_id = user_id
        self.subsystems_data = subsystems_data or {}
        self._build_layout()

    async def get_db(self) -> Any:
        if hasattr(self.bot, "get_db"):
            return await self.bot.get_db()
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "supabase_db", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.supabase_db)
        return db

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Header Section with guild icon thumbnail
        header_text = f"### {self.guild.name}"
        if self.guild.icon:
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_text),
                    accessory=discord.ui.Thumbnail(self.guild.icon.url),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(header_text))

        container.add_item(discord.ui.Separator(visible=True))

        # Overview & Stats
        created_ts = int(self.guild.created_at.timestamp())
        owner_str = f"<@{self.guild.owner_id}>" if self.guild.owner_id else "Unknown"
        total_members = self.guild.member_count or len(self.guild.members)
        bot_count = len([m for m in self.guild.members if m.bot])
        human_count = total_members - bot_count if total_members >= bot_count else len([m for m in self.guild.members if not m.bot])

        overview_text = (
            f"**Overview**\n"
            f"{EMOJI_REPLYCONT} **Name:** {self.guild.name}\n"
            f"{EMOJI_REPLYCONT} **ID:** `{self.guild.id}`\n"
            f"{EMOJI_REPLYCONT} **Owner:** {owner_str}\n"
            f"{EMOJI_REPLY} **Created:** <t:{created_ts}:F> (<t:{created_ts}:R>)\n\n"
            f"**Member Statistics**\n"
            f"{EMOJI_REPLYCONT} **Total Members:** `{total_members:,}`\n"
            f"{EMOJI_REPLYCONT} **Humans:** `{human_count:,}`\n"
            f"{EMOJI_REPLY} **Bots:** `{bot_count:,}`"
        )
        container.add_item(discord.ui.TextDisplay(overview_text))

        # Channel & Security Breakdown
        text_count = len(self.guild.text_channels)
        voice_count = len(self.guild.voice_channels)
        category_count = len(self.guild.categories)
        stage_count = len(self.guild.stage_channels)
        total_channels = len(self.guild.channels)

        verif_level = str(self.guild.verification_level).capitalize()
        explicit_filter = str(self.guild.explicit_content_filter).replace("_", " ").title()
        mfa_val = getattr(self.guild.mfa_level, "value", self.guild.mfa_level)
        mfa_req = "Required" if mfa_val and mfa_val > 0 else "Not Required"
        sys_ch = self.guild.system_channel.mention if self.guild.system_channel else "None"
        rules_ch = self.guild.rules_channel.mention if self.guild.rules_channel else "None"

        channels_security_text = (
            f"**Channel Breakdown**\n"
            f"{EMOJI_REPLYCONT} **Total Channels:** `{total_channels:,}`\n"
            f"{EMOJI_REPLYCONT} **Text:** `{text_count:,}` · **Voice:** `{voice_count:,}`\n"
            f"{EMOJI_REPLY} **Categories:** `{category_count:,}` · **Stage:** `{stage_count:,}`\n\n"
            f"**Discord Security & System Channels**\n"
            f"{EMOJI_REPLYCONT} **Verification Level:** `{verif_level}` · **2FA:** `{mfa_req}`\n"
            f"{EMOJI_REPLYCONT} **Explicit Filter:** `{explicit_filter}`\n"
            f"{EMOJI_REPLY} **System Channel:** {sys_ch} · **Rules Channel:** {rules_ch}"
        )
        container.add_item(discord.ui.TextDisplay(channels_security_text))
        container.add_item(discord.ui.Separator(visible=True))

        # Subsystems Grid
        transcribe_str = "Enabled" if self.transcribe_enabled else "Disabled"
        rules_badge = f"`{len(self.current_rules):,} chars`" if self.current_rules.strip() else "*Not set*"
        info_badge = f"`{len(self.current_info):,} chars`" if self.current_info.strip() else "*Not set*"

        alog_str = self.subsystems_data.get("alog_str", "*Not configured*")
        ai_status_str = self.subsystems_data.get("ai_status_str", "*Not bound*")
        ticket_status_str = self.subsystems_data.get("ticket_status_str", "*Not configured*")
        greet_status_str = self.subsystems_data.get("greet_status_str", "*Not configured*")
        invite_status_str = self.subsystems_data.get("invite_status_str", "*Not configured*")
        activity_status_str = self.subsystems_data.get("activity_status_str", "*Not configured*")

        subsystems_text = (
            f"**Dexel Server Configurations & Subsystems**\n"
            f"{EMOJI_REPLYCONT} **Server Rules**: {rules_badge}\n"
            f"{EMOJI_REPLYCONT} **Server Info**: {info_badge}\n"
            f"{EMOJI_REPLYCONT} **Voice Message Auto-Transcribe**: `{transcribe_str}`\n"
            f"{EMOJI_REPLYCONT} **AutoLog Audit System**: {alog_str}\n"
            f"{EMOJI_REPLYCONT} **AI Assistant Channel**: {ai_status_str}\n"
            f"{EMOJI_REPLYCONT} **Support Tickets**: {ticket_status_str}\n"
            f"{EMOJI_REPLYCONT} **Greetings & Gate**: {greet_status_str}\n"
            f"{EMOJI_REPLYCONT} **Invite Tracker**: {invite_status_str}\n"
            f"{EMOJI_REPLY} **Activity Tracker**: {activity_status_str}"
        )
        container.add_item(discord.ui.TextDisplay(subsystems_text))

        if self.current_info.strip():
            container.add_item(discord.ui.Separator(visible=True))
            info_preview = self.current_info[:350] + ("..." if len(self.current_info) > 350 else "")
            container.add_item(discord.ui.TextDisplay(f"**Custom Server Information**\n{info_preview}"))

        if self.current_rules.strip():
            container.add_item(discord.ui.Separator(visible=True))
            rules_preview = self.current_rules[:350] + ("..." if len(self.current_rules) > 350 else "")
            container.add_item(discord.ui.TextDisplay(f"**Server Rules Preview**\n```md\n{rules_preview}\n```"))

        container.add_item(discord.ui.Separator(visible=True))

        # Row 1: Action buttons
        row1 = discord.ui.ActionRow()
        rules_btn = discord.ui.Button(label="Server Rules", style=discord.ButtonStyle.primary, custom_id="srv_rules")
        rules_btn.callback = self._on_rules_click
        row1.add_item(rules_btn)

        edit_label = "Edit Server Info" if self.current_info else "Set Server Info"
        edit_btn = discord.ui.Button(label=edit_label, style=discord.ButtonStyle.secondary, custom_id="srv_edit_info")
        edit_btn.callback = self._on_edit_info_click
        row1.add_item(edit_btn)

        transcribe_style = discord.ButtonStyle.success if self.transcribe_enabled else discord.ButtonStyle.secondary
        transcribe_btn = discord.ui.Button(
            label=f"Voice Transcribe: {'ON' if self.transcribe_enabled else 'OFF'}",
            style=transcribe_style,
            custom_id="srv_toggle_transcribe",
        )
        transcribe_btn.callback = self._on_toggle_transcribe
        row1.add_item(transcribe_btn)

        container.add_item(row1)

        # Row 2: Subsystems Dropdown
        row2 = discord.ui.ActionRow()
        row2.add_item(ServerSubsystemSelect(self))
        container.add_item(row2)

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay(f"-# Requested by {self.guild.name} • Select an option below to configure any subsystem"))

        self.add_item(container)

    async def _on_rules_click(self, interaction: discord.Interaction) -> None:
        if not isinstance(interaction.user, discord.Member) or not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        perms = interaction.user.guild_permissions
        if not perms.manage_guild and not perms.administrator:
            await interaction.response.send_message(
                "You must have Manage Server or Administrator permission to configure server rules.",
                ephemeral=True,
            )
            return

        rules_view = RulesManagementView(
            bot=self.bot,
            guild=interaction.guild,
            user_id=interaction.user.id,
            current_rules=self.current_rules,
            parent_view=self,
        )
        await interaction.response.edit_message(view=rules_view)

    async def _on_edit_info_click(self, interaction: discord.Interaction) -> None:
        if not isinstance(interaction.user, discord.Member) or not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        perms = interaction.user.guild_permissions
        if not perms.manage_guild and not perms.administrator:
            await interaction.response.send_message(
                "You must have Manage Server or Administrator permission to edit server info.",
                ephemeral=True,
            )
            return

        modal = ServerInfoModal(self.bot, current_info=self.current_info)
        await interaction.response.send_modal(modal)

    async def _on_toggle_transcribe(self, interaction: discord.Interaction) -> None:
        if not isinstance(interaction.user, discord.Member) or not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        perms = interaction.user.guild_permissions
        if not perms.manage_guild and not perms.administrator:
            await interaction.response.send_message(
                "You must have Manage Server or Administrator permission to change voice settings.",
                ephemeral=True,
            )
            return

        db = await self.get_db()
        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        self.transcribe_enabled = not self.transcribe_enabled
        await db.set_guild_transcribe_setting(interaction.guild.id, self.transcribe_enabled)

        self._build_layout()
        await interaction.response.edit_message(view=self)


# Alias for backward compatibility
ServerInfoView = ServerLayoutView


class ServerCommands(commands.Cog):
    """Commands for inspecting and managing server-wide info, rules, and subsystems."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def get_db(self) -> Any:
        if hasattr(self.bot, "get_db"):
            return await self.bot.get_db()
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "supabase_db", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.supabase_db)
        return db

    async def build_server_layout_view(
        self,
        guild: discord.Guild,
        user_id: Optional[int] = None,
    ) -> ServerLayoutView:
        """Constructs the comprehensive Server Info & Settings Hub Components V2 LayoutView."""
        db = await self.get_db()

        custom_info = ""
        transcribe_enabled = True
        rules_text = ""

        # Subsystem status strings
        alog_str = "*Not configured*"
        ai_status_str = "*Not bound*"
        ticket_status_str = "*Not configured*"
        greet_status_str = "*Not configured*"
        invite_status_str = "*Not configured*"
        activity_status_str = "*Not configured*"

        if db:
            try:
                custom_info = await db.get_server_info_text(guild.id) or ""
            except Exception:
                pass

            try:
                rules_text = await db.get_server_rules(guild.id) or ""
            except Exception:
                pass

            try:
                transcribe_enabled = await db.get_guild_transcribe_setting(guild.id)
            except Exception:
                pass

            try:
                alog_cfg = await db.get_autolog_config(guild.id)
                if alog_cfg and alog_cfg.get("channel_id"):
                    alog_str = f"<#{alog_cfg['channel_id']}>"
                elif alog_cfg and not alog_cfg.get("enabled", True):
                    alog_str = "*Disabled*"
            except Exception:
                pass

            try:
                ai_cfg = await db.get_ai_config(guild.id)
                if ai_cfg and ai_cfg.get("channel_id"):
                    ai_status_str = f"<#{ai_cfg['channel_id']}> (`Active`)"
            except Exception:
                pass

            try:
                t_cfg = await db.get_ticket_config(guild.id)
                if t_cfg and t_cfg.get("category_id"):
                    ticket_status_str = f"<#{t_cfg['category_id']}>"
                elif t_cfg:
                    ticket_status_str = "*Disabled*"
            except Exception:
                pass

            try:
                greet_cfg = await db.get_greetings_config(guild.id)
                if greet_cfg:
                    join_ch = greet_cfg.get("join_channel_id")
                    leave_ch = greet_cfg.get("leave_channel_id")
                    if join_ch or leave_ch or greet_cfg.get("verify_gate_enabled"):
                        parts = []
                        if join_ch:
                            parts.append(f"Welcome: <#{join_ch}>")
                        else:
                            parts.append("Welcome: `OFF`")
                        if leave_ch:
                            parts.append(f"Leave: <#{leave_ch}>")
                        else:
                            parts.append("Leave: `OFF`")
                        if greet_cfg.get("verify_gate_enabled"):
                            parts.append("Gate: `ON`")
                        greet_status_str = " · ".join(parts)
            except Exception:
                pass

            try:
                inv_cfg = await db.get_invite_config(guild.id)
                if inv_cfg:
                    inv_on = "ON" if inv_cfg.get("enabled", True) else "OFF"
                    thresh = inv_cfg.get("fake_threshold_days", 3)
                    invite_status_str = f"Tracking: `{inv_on}` · `Anti-Fake: {thresh}d`"
            except Exception:
                pass

            try:
                act_cfg = await db.get_guild_activity_settings(guild.id)
                act_tiers = await db.get_guild_activity_role_tiers(guild.id)
                win_days = act_cfg.get("activity_window_days", 7)
                demote_str = "Demotions: ON" if act_cfg.get("remove_old_roles") else "Demotions: OFF"
                tiers_str = f"`{len(act_tiers)} role tiers`" if act_tiers else "`No tiers`"
                activity_status_str = f"Window: `{win_days}d` · `{demote_str}` · {tiers_str}"
            except Exception:
                pass

        subsystems_data = {
            "alog_str": alog_str,
            "ai_status_str": ai_status_str,
            "ticket_status_str": ticket_status_str,
            "greet_status_str": greet_status_str,
            "invite_status_str": invite_status_str,
            "activity_status_str": activity_status_str,
        }

        return ServerLayoutView(
            self.bot,
            guild=guild,
            current_info=custom_info,
            current_rules=rules_text,
            transcribe_enabled=transcribe_enabled,
            user_id=user_id,
            subsystems_data=subsystems_data,
        )

    async def build_server_embed_and_view(
        self,
        guild: discord.Guild,
        user_id: Optional[int] = None,
    ) -> tuple[Optional[discord.Embed], ServerLayoutView]:
        """Backward compatibility helper."""
        view = await self.build_server_layout_view(guild, user_id=user_id)
        return None, view

    @app_commands.command(name="server", description="Display detailed server information and manage server-level configurations")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def server(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer()
        view = await self.build_server_layout_view(interaction.guild, user_id=interaction.user.id)
        await interaction.followup.send(view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerCommands(bot))
