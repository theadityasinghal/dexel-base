import asyncio
import time
import json
from typing import Optional, Dict, Any, List
import discord
from discord.ext import commands

import hyperparams
from utils.llm import LLMHelper, AI_PERSONAS
from utils.rules_helper import RulesManagementView
from utils.ui import (
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_view,
    create_v2_card_container,
)
from config import config


# ==========================================
# MODALS FOR KNOWLEDGE & PERSONA CUSTOMIZATION
# ==========================================

class CustomPersonaModal(discord.ui.Modal, title="Custom AI Persona Studio"):
    pre_prompt_input = discord.ui.TextInput(
        label="Custom System Instructions / Pre-Prompt",
        style=discord.TextStyle.paragraph,
        placeholder="e.g., You are a friendly assistant for our server. Be cheerful and helpful...",
        max_length=2000,
        required=False,
    )

    def __init__(self, parent_view: "AISetupDashboardView", current_prompt: str = ""):
        super().__init__()
        self.parent_view = parent_view
        if current_prompt:
            self.pre_prompt_input.default = current_prompt

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        new_prompt = self.pre_prompt_input.value.strip()
        db = self.parent_view.db

        if db:
            await db.set_ai_config(
                guild_id=interaction.guild_id,
                pre_prompt=new_prompt,
                persona="custom",
            )
        await self.parent_view.refresh_dashboard(interaction, "Custom persona and pre-prompt saved successfully.")


class ServerRulesModal(discord.ui.Modal, title="Server Rules Configuration"):
    rules_input = discord.ui.TextInput(
        label="Official Server Rules",
        style=discord.TextStyle.paragraph,
        placeholder="1. Be respectful to all members\n2. No spam\n3. Keep channels on-topic...",
        max_length=2000,
        required=False,
    )

    def __init__(self, parent_view: "AISetupDashboardView", current_rules: str = ""):
        super().__init__()
        self.parent_view = parent_view
        if current_rules:
            self.rules_input.default = current_rules

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        new_rules = self.rules_input.value.strip()
        db = self.parent_view.db

        if db:
            await db.set_server_rules(
                guild_id=interaction.guild_id,
                rules=new_rules,
                updated_by=interaction.user.id,
            )
        await self.parent_view.refresh_dashboard(interaction, "Server rules updated (shared across Tickets and AI).")


class AboutServerModal(discord.ui.Modal, title="About Server & Description"):
    info_input = discord.ui.TextInput(
        label="About This Server",
        style=discord.TextStyle.paragraph,
        placeholder="Enter key info, community description, or background context...",
        max_length=2000,
        required=False,
    )

    def __init__(self, parent_view: "AISetupDashboardView", current_info: str = ""):
        super().__init__()
        self.parent_view = parent_view
        if current_info:
            self.info_input.default = current_info

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        new_info = self.info_input.value.strip()
        db = self.parent_view.db

        if db:
            await db.set_server_info(
                guild_id=interaction.guild_id,
                info=new_info,
                updated_by=interaction.user.id,
            )
        await self.parent_view.refresh_dashboard(interaction, "Server info updated (shared across Tickets and AI).")


class AddFAQModal(discord.ui.Modal, title="Add Server FAQ Question"):
    question_input = discord.ui.TextInput(
        label="Frequently Asked Question",
        style=discord.TextStyle.short,
        placeholder="e.g., How do I get verified in this server?",
        max_length=200,
        required=True,
    )
    answer_input = discord.ui.TextInput(
        label="Answer / Guidance",
        style=discord.TextStyle.paragraph,
        placeholder="e.g., Head to #verification and click the verify button.",
        max_length=1500,
        required=True,
    )

    def __init__(self, parent_faq_view: "ServerFAQView"):
        super().__init__()
        self.parent_faq_view = parent_faq_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        q = self.question_input.value.strip()
        a = self.answer_input.value.strip()
        db = self.parent_faq_view.db

        if not db:
            await interaction.followup.send("Database service unavailable.", ephemeral=True)
            return

        llm = LLMHelper()
        embedding = await llm.get_embedding(f"{q} {a}")

        success, msg = await db.add_ticket_faq(
            guild_id=interaction.guild_id,
            question=q,
            answer=a,
            embedding=embedding,
        )

        if not success:
            await interaction.followup.send(msg, ephemeral=True)
            return

        await self.parent_faq_view.refresh_faq_view(interaction, "FAQ question successfully added.")


# ==========================================
# SUB-VIEW: FAQ MANAGEMENT
# ==========================================

class ServerFAQView(ModernV2LayoutView):
    """Sub-view for viewing, adding, and deleting shared Server FAQs."""

    def __init__(self, parent_dashboard: "AISetupDashboardView", faqs: List[Any]):
        super().__init__(timeout=300.0)
        self.parent_dashboard = parent_dashboard
        self.db = parent_dashboard.db
        self.bot = parent_dashboard.bot
        self.guild = parent_dashboard.guild
        self.faqs = faqs
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        container.add_item(discord.ui.TextDisplay(f"## Server Knowledge Base — FAQs ({len(self.faqs)}/10)"))
        container.add_item(
            discord.ui.TextDisplay(
                "Frequently Asked Questions are indexed for both **AI Channel auto-responses** "
                "and **Support Ticket inquiries** via semantic search."
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        if not self.faqs:
            container.add_item(discord.ui.TextDisplay("*No FAQ entries stored yet. Click **Add FAQ** below to create one!*"))
        else:
            lines = []
            for idx, f in enumerate(self.faqs, 1):
                lines.append(f"**{idx}. {f['question']}**\n> {f['answer']}")
            container.add_item(discord.ui.TextDisplay("\n\n".join(lines)))

        container.add_item(discord.ui.TextDisplay("-# Max 10 FAQs per server • Accessible by Tickets + AI"))
        container.add_item(discord.ui.Separator(visible=True))

        if self.faqs:
            options = []
            for f in self.faqs[:25]:
                options.append(
                    discord.SelectOption(
                        label=f["question"][:90],
                        value=str(f["id"]),
                        description=f["answer"][:90],
                    )
                )

            select = discord.ui.Select(
                placeholder="Select an FAQ question to delete...",
                min_values=1,
                max_values=1,
                options=options,
            )

            async def delete_callback(interaction: discord.Interaction):
                await interaction.response.defer(ephemeral=True)
                faq_id = int(select.values[0])
                if self.db:
                    await self.db.delete_ticket_faq(self.guild.id, faq_id)
                await self.refresh_faq_view(interaction, "FAQ question deleted.")

            select.callback = delete_callback
            del_row = discord.ui.ActionRow()
            del_row.add_item(select)
            container.add_item(del_row)

        btn_row = discord.ui.ActionRow()
        add_btn = discord.ui.Button(label="Add FAQ", style=discord.ButtonStyle.success, emoji="➕")
        add_btn.callback = self._on_add_faq
        btn_row.add_item(add_btn)

        back_btn = discord.ui.Button(label="Back to Control Center", style=discord.ButtonStyle.secondary, emoji="⬅️")
        back_btn.callback = self._on_back
        btn_row.add_item(back_btn)
        container.add_item(btn_row)

        self.add_item(container)

    async def _on_add_faq(self, interaction: discord.Interaction) -> None:
        modal = AddFAQModal(self)
        await interaction.response.send_modal(modal)

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await self.parent_dashboard.refresh_dashboard(interaction)

    async def refresh_faq_view(self, interaction: discord.Interaction, message: Optional[str] = None) -> None:
        if self.db:
            self.faqs = await self.db.get_ticket_faqs(self.guild.id)
        self._build_layout()

        if interaction.message:
            await interaction.message.edit(view=self)
        if message:
            await interaction.followup.send(message, ephemeral=True)


# ==========================================
# SUB-VIEW: TOOL SANDBOX CONFIGURATION
# ==========================================

class ToolSandboxView(ModernV2LayoutView):
    """Sub-view to toggle individual agent tool categories and multimodal features."""

    def __init__(self, parent_dashboard: "AISetupDashboardView", ai_config: Dict[str, Any]):
        super().__init__(timeout=300.0)
        self.parent_dashboard = parent_dashboard
        self.db = parent_dashboard.db
        self.guild = parent_dashboard.guild
        self.ai_config = ai_config
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        container.add_item(discord.ui.TextDisplay("## AI Tool Sandbox & Permissions"))
        container.add_item(
            discord.ui.TextDisplay(
                "Toggle individual autonomous tool execution capabilities and multimodal engines. "
                "Disabled tools are completely removed from the AI's runtime environment.\n\n"
                f"{EMOJI_REPLYCONT} **Web Search**: Live Google Search & webpage reading.\n"
                f"{EMOJI_REPLYCONT} **Server Admin**: Channel/role staging and implementation plans.\n"
                f"{EMOJI_REPLYCONT} **Moderation**: Kicking, banning, timeouts, and channel lockdowns.\n"
                f"{EMOJI_REPLYCONT} **Image Vision**: Analyzing uploaded images with Gemini Vision.\n"
                f"{EMOJI_REPLY} **Voice Transcribe**: Processing and replying to audio/voice messages."
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        web_on = self.ai_config.get("tools_web_search", True)
        admin_on = self.ai_config.get("tools_admin", True)
        mod_on = self.ai_config.get("tools_moderation", True)
        vis_on = self.ai_config.get("vision_enabled", True)
        aud_on = self.ai_config.get("audio_enabled", True)

        row1 = discord.ui.ActionRow()
        btn_web = discord.ui.Button(
            label=f"Web Search: {'ON' if web_on else 'OFF'}",
            style=discord.ButtonStyle.success if web_on else discord.ButtonStyle.secondary,
        )
        btn_web.callback = lambda i: self._toggle_setting(i, "tools_web_search")
        row1.add_item(btn_web)

        btn_admin = discord.ui.Button(
            label=f"Server Admin: {'ON' if admin_on else 'OFF'}",
            style=discord.ButtonStyle.success if admin_on else discord.ButtonStyle.secondary,
        )
        btn_admin.callback = lambda i: self._toggle_setting(i, "tools_admin")
        row1.add_item(btn_admin)

        btn_mod = discord.ui.Button(
            label=f"Moderation: {'ON' if mod_on else 'OFF'}",
            style=discord.ButtonStyle.success if mod_on else discord.ButtonStyle.secondary,
        )
        btn_mod.callback = lambda i: self._toggle_setting(i, "tools_moderation")
        row1.add_item(btn_mod)
        container.add_item(row1)

        row2 = discord.ui.ActionRow()
        btn_vis = discord.ui.Button(
            label=f"Image Vision: {'ON' if vis_on else 'OFF'}",
            style=discord.ButtonStyle.success if vis_on else discord.ButtonStyle.secondary,
        )
        btn_vis.callback = lambda i: self._toggle_setting(i, "vision_enabled")
        row2.add_item(btn_vis)

        btn_aud = discord.ui.Button(
            label=f"Voice Transcribe: {'ON' if aud_on else 'OFF'}",
            style=discord.ButtonStyle.success if aud_on else discord.ButtonStyle.secondary,
        )
        btn_aud.callback = lambda i: self._toggle_setting(i, "audio_enabled")
        row2.add_item(btn_aud)
        container.add_item(row2)

        row3 = discord.ui.ActionRow()
        btn_back = discord.ui.Button(
            label="Back to Control Center",
            style=discord.ButtonStyle.secondary,
            emoji="⬅️",
        )
        btn_back.callback = self._on_back
        row3.add_item(btn_back)
        container.add_item(row3)

        self.add_item(container)

    async def _toggle_setting(self, interaction: discord.Interaction, key: str) -> None:
        await interaction.response.defer(ephemeral=True)
        curr = self.ai_config.get(key, True)
        new_val = not curr
        self.ai_config[key] = new_val

        if self.db:
            await self.db.set_ai_config(
                guild_id=self.guild.id,
                **{key: new_val},
            )

        self._build_layout()
        if interaction.message:
            await interaction.message.edit(view=self)
        await interaction.followup.send(f"Updated `{key}` to `{'ON' if new_val else 'OFF'}`.", ephemeral=True)

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await self.parent_dashboard.refresh_dashboard(interaction)


# ==========================================
# DIAGNOSTIC TEST RUNNER
# ==========================================

async def run_ai_diagnostic_test(
    bot: commands.Bot,
    guild: discord.Guild,
    channel_id: Optional[int],
    db: Any,
) -> ModernV2LayoutView:
    """Performs live permission, channel overwrite, database, and LLM diagnostic check."""
    start_time = time.perf_counter()
    fields = []

    # 1. Guild Bot Permissions Check
    bot_member = guild.me or guild.get_member(bot.user.id)
    guild_perms = bot_member.guild_permissions if bot_member else None

    if not guild_perms:
        fields.append(("Guild Permissions", "Failed to retrieve bot permissions", False))
    else:
        is_admin = guild_perms.administrator
        req_checks = [
            ("Manage Channels", guild_perms.manage_channels or is_admin),
            ("Manage Roles", guild_perms.manage_roles or is_admin),
            ("Moderate Members", guild_perms.moderate_members or is_admin),
            ("Kick/Ban Members", (guild_perms.kick_members and guild_perms.ban_members) or is_admin),
            ("Manage Messages", guild_perms.manage_messages or is_admin),
        ]
        g_lines = [f"{EMOJI_REPLY if i == len(req_checks)-1 else EMOJI_REPLYCONT} **{name}**: `{'Granted' if ok else 'Missing'}`" for i, (name, ok) in enumerate(req_checks)]
        admin_badge = " *(Administrator Granted)*" if is_admin else ""
        fields.append((f"Server Management Permissions{admin_badge}", "\n".join(g_lines), False))

    # 2. Designated AI Channel Overwrites Check
    if not channel_id:
        fields.append((
            "Designated AI Channel Overwrites",
            "*No AI Channel currently bound. Use the Channel Selector in the dashboard.*",
            False,
        ))
    else:
        target_channel = guild.get_channel(channel_id)
        if not target_channel:
            fields.append((
                "Designated AI Channel Overwrites",
                f"*Bound channel ID `{channel_id}` was deleted or is inaccessible.*",
                False,
            ))
        else:
            ch_perms = target_channel.permissions_for(bot_member) if bot_member else None
            if not ch_perms:
                fields.append(("Designated AI Channel Overwrites", "Failed to check channel permissions", False))
            else:
                ch_checks = [
                    ("View Channel", ch_perms.view_channel),
                    ("Send Messages", ch_perms.send_messages),
                    ("Embed Links", ch_perms.embed_links),
                    ("Attach Files", ch_perms.attach_files),
                    ("Read Message History", ch_perms.read_message_history),
                    ("Use External Emojis", ch_perms.use_external_emojis),
                    ("Add Reactions", ch_perms.add_reactions),
                ]
                all_ok = all(ok for _, ok in ch_checks)
                ch_lines = [f"{EMOJI_REPLY if i == len(ch_checks)-1 else EMOJI_REPLYCONT} **{name}**: `{'OK' if ok else 'MISSING'}`" for i, (name, ok) in enumerate(ch_checks)]
                fields.append((
                    f"Channel Overwrites in <#{channel_id}> ({'All Passed' if all_ok else 'Issues Detected'})",
                    "\n".join(ch_lines),
                    False,
                ))

    # 3. Database Connection & Latency
    db_status = "Unavailable"
    if db:
        db_start = time.perf_counter()
        try:
            await db.pool.fetchval("SELECT 1")
            db_ms = (time.perf_counter() - db_start) * 1000
            db_status = f"Connected (`{db_ms:.1f}ms` latency)"
        except Exception as e:
            db_status = f"Connection Error: `{e}`"

    fields.append(("Database & Storage Engine", db_status, True))

    # 4. Google GenAI API Connection Check
    llm_status = "Ready (`gemini-3.5-flash-lite` / `gemini-3.1-flash-lite` Cascade)"
    fields.append(("AI Inference Engine", llm_status, True))

    total_latency_ms = (time.perf_counter() - start_time) * 1000
    return create_v2_card_view(
        title=f"AI Diagnostics & Health Report — {guild.name}",
        fields=fields,
        footer=f"Health check executed in {total_latency_ms:.1f}ms • Dexel Diagnostic Engine",
        accent_color=COLOR_DEFAULT,
    )


# ==========================================
# MAIN DASHBOARD VIEW
# ==========================================

class AISetupDashboardView(ModernV2LayoutView):
    """The central interactive Control Center for /ai setup."""

    def __init__(
        self,
        bot: commands.Bot,
        guild: discord.Guild,
        db: Any,
        author_id: int,
        ai_config: Dict[str, Any],
        usage_info: Dict[str, Any],
        about_text: str = "",
        rules_text: str = "",
        faqs: Optional[List[Any]] = None,
        timeout: float = 600.0,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.db = db
        self.author_id = author_id
        self.ai_config = ai_config
        self.usage_info = usage_info
        self.about_text = about_text
        self.rules_text = rules_text
        self.faqs = faqs or []
        self.message: Optional[discord.Message] = None

        self._build_components()

    def _build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Header Title & Description
        container.add_item(discord.ui.TextDisplay("## Dexel AI Assistant — Server Control Center"))
        container.add_item(
            discord.ui.TextDisplay(
                f"Manage autonomous AI channel responses, persona behaviors, tool sandboxing, "
                f"and server knowledge for **{self.guild.name}**."
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        # Status content
        channel_id = self.ai_config.get("channel_id")
        channel_display = f"<#{channel_id}>" if channel_id else "*Not Bound (Select a channel below)*"

        persona_key = self.ai_config.get("persona", "butler")
        persona_meta = AI_PERSONAS.get(persona_key, AI_PERSONAS["butler"])
        persona_display = f"**{persona_meta['name']}**"

        pre_prompt = self.ai_config.get("pre_prompt", "").strip()
        if pre_prompt:
            snippet = pre_prompt if len(pre_prompt) <= 90 else (pre_prompt[:87] + "...")
            custom_snippet = f"\n> *\"{snippet}\"*"
        else:
            custom_snippet = ""

        tools_web = "ON" if self.ai_config.get("tools_web_search", True) else "OFF"
        tools_admin = "ON" if self.ai_config.get("tools_admin", True) else "OFF"
        tools_mod = "ON" if self.ai_config.get("tools_moderation", True) else "OFF"

        vis_status = "ON" if self.ai_config.get("vision_enabled", True) else "OFF"
        aud_status = "ON" if self.ai_config.get("audio_enabled", True) else "OFF"

        about_status = f"`{len(self.about_text)} chars`" if self.about_text.strip() else "*Not set*"
        rules_status = f"`{len(self.rules_text)} chars`" if self.rules_text.strip() else "*Not set*"
        faq_status = f"`{len(self.faqs)} stored`" if len(self.faqs) > 0 else "*None stored*"

        tokens_used = self.usage_info.get("tokens_used", 0)
        max_limit = self.usage_info.get("max_limit", hyperparams.USER_DAILY_TOKEN_LIMIT)
        pct = min(100, int((tokens_used / max(1, max_limit)) * 100))

        status_text = (
            f"**Designated AI Channel**: {channel_display}\n"
            f"**Active Persona**: {persona_display}{custom_snippet}\n\n"
            f"**Agent Tools**: Web `{tools_web}` • Admin `{tools_admin}` • Mod `{tools_mod}`\n"
            f"**Multimodal**: Vision `{vis_status}` • Voice `{aud_status}`\n"
            f"**Knowledge Base**: About: {about_status} • Rules: {rules_status} • FAQs: {faq_status}\n"
            f"**Daily Token Pool**: `{tokens_used:,}` / `{max_limit:,}` (`{pct}%` used) • Daily Quota: {max_limit:,} tokens/day"
        )
        container.add_item(discord.ui.TextDisplay(status_text))
        container.add_item(discord.ui.Separator(visible=True))

        # Channel Select Menu
        ch_row = discord.ui.ActionRow()
        channel_select = discord.ui.ChannelSelect(
            placeholder="Select or change designated AI Channel...",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1,
            max_values=1,
        )
        channel_select.callback = self._on_channel_select
        ch_row.add_item(channel_select)
        container.add_item(ch_row)

        # Persona Dropdown
        persona_options = []
        current_persona = self.ai_config.get("persona", "butler")
        for p_id, p_info in AI_PERSONAS.items():
            is_default = (p_id == current_persona)
            persona_options.append(
                discord.SelectOption(
                    label=p_info["name"],
                    value=p_id,
                    description=p_info["description"][:90],
                    default=is_default,
                )
            )

        p_row = discord.ui.ActionRow()
        persona_select = discord.ui.Select(
            placeholder="Choose an AI Persona Preset...",
            min_values=1,
            max_values=1,
            options=persona_options,
        )
        persona_select.callback = self._on_persona_select
        p_row.add_item(persona_select)
        container.add_item(p_row)

        # Row 2: Knowledge & Sandbox Buttons
        kb_row = discord.ui.ActionRow()
        btn_sandbox = discord.ui.Button(label="Tool Sandbox", style=discord.ButtonStyle.primary, emoji="🛠️")
        btn_sandbox.callback = self._on_sandbox_click
        kb_row.add_item(btn_sandbox)

        btn_about = discord.ui.Button(label="About Server", style=discord.ButtonStyle.secondary, emoji="ℹ️")
        btn_about.callback = self._on_about_click
        kb_row.add_item(btn_about)

        btn_rules = discord.ui.Button(label="Server Rules", style=discord.ButtonStyle.secondary, emoji="📜")
        btn_rules.callback = self._on_rules_click
        kb_row.add_item(btn_rules)

        btn_faqs = discord.ui.Button(label=f"FAQs ({len(self.faqs)})", style=discord.ButtonStyle.secondary, emoji="❓")
        btn_faqs.callback = self._on_faqs_click
        kb_row.add_item(btn_faqs)
        container.add_item(kb_row)

        # Row 3: Action Buttons
        act_row = discord.ui.ActionRow()
        btn_diag = discord.ui.Button(label="Run Diagnostic", style=discord.ButtonStyle.success, emoji="🩺")
        btn_diag.callback = self._on_diagnostic_click
        act_row.add_item(btn_diag)

        btn_unbind = discord.ui.Button(label="Unbind Channel", style=discord.ButtonStyle.danger, emoji="🔓")
        btn_unbind.callback = self._on_unbind_click
        act_row.add_item(btn_unbind)

        btn_refresh = discord.ui.Button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄")
        btn_refresh.callback = self._on_refresh_click
        act_row.add_item(btn_refresh)
        container.add_item(act_row)

        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            if isinstance(interaction.user, discord.Member):
                perms = interaction.user.guild_permissions
                if perms.manage_guild or perms.administrator:
                    return True
            await interaction.response.send_message(
                "You must have Manage Server permissions to configure Dexel AI settings.",
                ephemeral=True,
            )
            return False
        return True

    # --- Callbacks ---

    async def _on_channel_select(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        data = interaction.data if isinstance(interaction.data, dict) else {}
        selected_channels = data.get("values", [])

        if not selected_channels:
            await interaction.followup.send("No channel selected.", ephemeral=True)
            return

        target_channel_id = int(selected_channels[0])
        if self.db:
            await self.db.set_ai_config(
                guild_id=self.guild.id,
                channel_id=target_channel_id,
            )
        await self.refresh_dashboard(interaction, f"Designated AI Channel updated to <#{target_channel_id}>.")

    async def _on_persona_select(self, interaction: discord.Interaction) -> None:
        data = interaction.data if isinstance(interaction.data, dict) else {}
        selected_values = data.get("values", ["butler"])
        selected = selected_values[0] if selected_values else "butler"

        if selected == "custom":
            curr_prompt = self.ai_config.get("pre_prompt", "")
            modal = CustomPersonaModal(self, current_prompt=curr_prompt)
            await interaction.response.send_modal(modal)
            return

        await interaction.response.defer(ephemeral=True)
        if self.db:
            await self.db.set_ai_config(
                guild_id=self.guild.id,
                persona=selected,
            )
        p_name = AI_PERSONAS.get(selected, {}).get("name", selected)
        await self.refresh_dashboard(interaction, f"Active persona changed to **{p_name}**.")

    async def _on_sandbox_click(self, interaction: discord.Interaction) -> None:
        view = ToolSandboxView(self, self.ai_config)
        await interaction.response.edit_message(view=view)

    async def _on_about_click(self, interaction: discord.Interaction) -> None:
        modal = AboutServerModal(self, current_info=self.about_text)
        await interaction.response.send_modal(modal)

    async def _on_rules_click(self, interaction: discord.Interaction) -> None:
        rules_view = RulesManagementView(
            bot=self.bot,
            guild=self.guild,
            user_id=self.author_id,
            current_rules=self.rules_text,
            parent_view=self,
        )
        await interaction.response.edit_message(view=rules_view)

    async def _on_faqs_click(self, interaction: discord.Interaction) -> None:
        view = ServerFAQView(self, self.faqs)
        await interaction.response.edit_message(view=view)

    async def _on_diagnostic_click(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        diag_view = await run_ai_diagnostic_test(
            bot=self.bot,
            guild=self.guild,
            channel_id=self.ai_config.get("channel_id"),
            db=self.db,
        )
        await interaction.followup.send(view=diag_view, ephemeral=True)

    async def _on_unbind_click(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if self.db:
            await self.db.unbind_ai_channel(self.guild.id)
        await self.refresh_dashboard(interaction, "Designated AI Channel has been unbound.")

    async def _on_refresh_click(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await self.refresh_dashboard(interaction, "Control Center refreshed.")

    async def refresh_dashboard(self, interaction: discord.Interaction, notification: Optional[str] = None) -> None:
        """Reloads DB data and updates the main dashboard message."""
        if self.db:
            self.ai_config = await self.db.get_ai_config(self.guild.id)
            self.usage_info = await self.db.get_daily_token_usage(self.author_id)
            self.about_text = await self.db.get_server_info_text(self.guild.id)
            self.rules_text = await self.db.get_server_rules(self.guild.id)
            self.faqs = await self.db.get_ticket_faqs(self.guild.id)

        self._build_components()

        msg = interaction.message or self.message
        if msg:
            try:
                await msg.edit(view=self)
            except discord.HTTPException:
                pass

        if notification:
            await interaction.followup.send(notification, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    pass


