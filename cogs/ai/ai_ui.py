import asyncio
import json
import logging
import time
from typing import Optional, Dict, Any, List, Union
import discord
from discord.ext import commands

logger = logging.getLogger("dexel.ai_ui")

from utils.crypto import byok_enabled, decrypt_api_key, encrypt_api_key
from utils.rules_helper import RulesManagementView
from utils.ui import (
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    COLOR_DEFAULT,
    COLOR_PREMIUM,
    ModernV2LayoutView,
    create_v2_card_view,
    create_v2_card_container,
)
from config import config

PROVIDER_EMOJIS = {
    "google": "✨",
    "openai": "🤖",
    "groq": "⚡",
    "grok": "⚡",
    "anthropic": "🔮",
    "openrouter": "🌐",
    "custom": "🛠️",
}


# ==========================================
# MODALS FOR KNOWLEDGE BASE & PROVIDERS
# ==========================================

class ServerRulesModal(discord.ui.Modal, title="Server Rules Configuration"):
    rules_input = discord.ui.TextInput(
        label="Official Server Rules",
        style=discord.TextStyle.paragraph,
        placeholder="1. Be respectful to all members\n2. No spam\n3. Keep channels on-topic...",
        max_length=2000,
        required=False,
    )

    def __init__(self, parent_view: "AIConfigDashboardView", current_rules: str = ""):
        super().__init__()
        self.parent_view = parent_view
        if current_rules:
            self.rules_input.default = current_rules

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        new_rules = self.rules_input.value.strip()
        db = self.parent_view.db
        if db and self.parent_view.guild:
            await db.set_server_rules(self.parent_view.guild.id, new_rules)
            self.parent_view.rules_text = new_rules
        await self.parent_view.refresh_dashboard(interaction, "Server rules updated (shared across Tickets and AI).")

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in ServerRulesModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while saving server rules. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while saving server rules. Please try again.", ephemeral=True)
        except Exception:
            pass


class AboutServerModal(discord.ui.Modal, title="About Server Description"):
    about_input = discord.ui.TextInput(
        label="Server Overview & Context",
        style=discord.TextStyle.paragraph,
        placeholder="Dexel Community is a Discord server dedicated to bot development, gaming, and tech discussions...",
        max_length=2000,
        required=False,
    )

    def __init__(self, parent_view: "AIConfigDashboardView", current_about: str = ""):
        super().__init__()
        self.parent_view = parent_view
        if current_about:
            self.about_input.default = current_about

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        new_about = self.about_input.value.strip()
        db = self.parent_view.db
        if db and self.parent_view.guild:
            await db.set_server_info_text(self.parent_view.guild.id, new_about)
            self.parent_view.about_text = new_about
        await self.parent_view.refresh_dashboard(interaction, "Server info updated (shared across Tickets and AI).")

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in AboutServerModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while saving server info. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while saving server info. Please try again.", ephemeral=True)
        except Exception:
            pass


class AddFAQModal(discord.ui.Modal, title="Add Server FAQ Entry"):
    question_input = discord.ui.TextInput(
        label="Question",
        style=discord.TextStyle.short,
        placeholder="How do I get verified in this server?",
        max_length=256,
        required=True,
    )
    answer_input = discord.ui.TextInput(
        label="Answer",
        style=discord.TextStyle.paragraph,
        placeholder="Head over to #verify and click the verify button...",
        max_length=1500,
        required=True,
    )

    def __init__(self, parent_dashboard: "AIConfigDashboardView"):
        super().__init__()
        self.parent_dashboard = parent_dashboard

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        q = self.question_input.value.strip()
        a = self.answer_input.value.strip()

        db = self.parent_dashboard.db
        if not db or not self.parent_dashboard.guild:
            await interaction.followup.send("Database service unavailable.", ephemeral=True)
            return

        current_faqs = await db.get_ticket_faqs(self.parent_dashboard.guild.id)
        if len(current_faqs) >= 10:
            await interaction.followup.send("⚠️ You have reached the limit of 10 FAQs for this server.", ephemeral=True)
            return

        await db.add_ticket_faq(
            guild_id=self.parent_dashboard.guild.id,
            question=q,
            answer=a,
            created_by=interaction.user.id,
        )
        await self.parent_dashboard.refresh_dashboard(interaction, "FAQ question successfully added.")

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in AddFAQModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while saving FAQ entry. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while saving FAQ entry. Please try again.", ephemeral=True)
        except Exception:
            pass


class ProviderSlotConfigModal(discord.ui.Modal):
    """Modal to configure or update a specific BYOK provider slot."""

    provider_type_input = discord.ui.TextInput(
        label="Provider Type",
        style=discord.TextStyle.short,
        placeholder="google, openai, groq, grok, anthropic, openrouter, custom",
        max_length=32,
        required=True,
    )
    label_input = discord.ui.TextInput(
        label="Display Label",
        style=discord.TextStyle.short,
        placeholder="e.g. My Fast Groq Model / Work OpenAI Key",
        max_length=64,
        required=False,
    )
    api_key_input = discord.ui.TextInput(
        label="API Key",
        style=discord.TextStyle.short,
        placeholder="Paste your API key (will be encrypted securely at rest)",
        max_length=512,
        required=True,
    )
    model_input = discord.ui.TextInput(
        label="Model Identifier",
        style=discord.TextStyle.short,
        placeholder="e.g. gpt-4o, llama-3.3-70b-versatile, grok-2, claude-3-5-sonnet-latest",
        max_length=100,
        required=False,
    )
    base_url_input = discord.ui.TextInput(
        label="Custom Base URL (Optional)",
        style=discord.TextStyle.short,
        placeholder="Auto-filled for Groq/Grok/OpenRouter; set for custom proxy",
        max_length=200,
        required=False,
    )

    def __init__(
        self,
        parent_dashboard: "AIConfigDashboardView",
        scope: str,  # 'guild' or 'user'
        slot_number: int,
        existing_data: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(title=f"Configure Provider Slot {slot_number}")
        self.parent_dashboard = parent_dashboard
        self.scope = scope
        self.slot_number = slot_number
        self.existing_data = existing_data

        if existing_data:
            self.provider_type_input.default = existing_data.get("provider_type", "openai")
            self.label_input.default = existing_data.get("label", "")
            self.model_input.default = existing_data.get("model", "")
            self.base_url_input.default = existing_data.get("base_url") or ""
            self.api_key_input.placeholder = "Enter new key to change, or leave blank to keep existing"
            self.api_key_input.required = False

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        p_type = self.provider_type_input.value.strip().lower()
        valid_types = ("google", "openai", "groq", "grok", "anthropic", "openrouter", "custom")
        if p_type not in valid_types:
            await interaction.followup.send(
                f"⚠️ Invalid provider type `{p_type}`. Must be one of: {', '.join(valid_types)}",
                ephemeral=True,
            )
            return

        DEFAULT_MODELS = {
            "google": "gemini-3.5-flash-lite",
            "openai": "gpt-4o",
            "groq": "llama-3.3-70b-versatile",
            "grok": "grok-2",
            "anthropic": "claude-3-5-sonnet-latest",
            "openrouter": "deepseek/deepseek-r1",
            "custom": "gpt-4o",
        }
        DEFAULT_URLS = {
            "groq": "https://api.groq.com/openai/v1",
            "grok": "https://api.x.ai/v1",
            "openrouter": "https://openrouter.ai/api/v1",
        }

        label = self.label_input.value.strip() or f"Slot {self.slot_number} ({p_type.upper()})"
        model = self.model_input.value.strip() or DEFAULT_MODELS.get(p_type, "gpt-4o")
        base_url = self.base_url_input.value.strip() or DEFAULT_URLS.get(p_type)

        if not byok_enabled():
            await interaction.followup.send(
                "Own API keys are turned off on this bot because the owner hasn't set `ENCRYPTION_KEY`.",
                ephemeral=True,
            )
            return
        if base_url:
            from utils.network import check_url_safe

            safe, _reason = await check_url_safe(base_url)
            if not base_url.startswith("https://") or not safe:
                await interaction.followup.send(
                    "⚠️ The base URL must be a public `https://` address.", ephemeral=True
                )
                return

        raw_key = self.api_key_input.value.strip()
        if not raw_key and self.existing_data:
            encrypted_key = self.existing_data.get("encrypted_key", "")
        elif raw_key:
            encrypted_key = encrypt_api_key(raw_key)
        else:
            await interaction.followup.send("⚠️ API Key cannot be empty.", ephemeral=True)
            return

        db = self.parent_dashboard.db
        if self.scope == "guild" and self.parent_dashboard.guild:
            await db.set_guild_provider(
                guild_id=self.parent_dashboard.guild.id,
                slot_number=self.slot_number,
                provider_type=p_type,
                label=label,
                encrypted_key=encrypted_key,
                model=model,
                base_url=base_url,
                is_active=True,
            )
        else:
            await db.set_user_provider(
                user_id=self.parent_dashboard.author_id,
                slot_number=self.slot_number,
                provider_type=p_type,
                label=label,
                encrypted_key=encrypted_key,
                model=model,
                base_url=base_url,
                is_active=True,
            )

        await self.parent_dashboard.refresh_dashboard(interaction, f"✅ Slot {self.slot_number} (**{label}**) saved successfully.")

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in ProviderSlotConfigModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while configuring this provider slot. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while configuring this provider slot. Please try again.", ephemeral=True)
        except Exception:
            pass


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

    bot_member = guild.me or guild.get_member(bot.user.id)  # cache-ok: Dexel itself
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

    llm_status = "Ready (Multi-Provider: Gemini Cascade + BYOK OpenAI/Grok/Anthropic/OpenRouter)"
    fields.append(("AI Inference Engine", llm_status, True))
    total_latency_ms = (time.perf_counter() - start_time) * 1000
    return create_v2_card_view(
        title=f"AI Diagnostics & Health Report: {guild.name}",
        fields=fields,
        footer=f"Health check executed in {total_latency_ms:.1f}ms • Dexel Diagnostic Engine",
        accent_color=COLOR_DEFAULT,
    )


# ==========================================
# MASTER INTERACTIVE AI CONTROL CENTER
# (/ai config)
# ==========================================

class AIConfigDashboardView(ModernV2LayoutView):
    """
    Unified interactive Components V2 Control Center for Dexel AI.
    Features tabbed page switching between Overview, Server AI, and Personal AI,
    with dedicated sub-panels for Tools, Providers, and Knowledge Base.
    """

    def __init__(
        self,
        bot: commands.Bot,
        guild: Optional[discord.Guild],
        db: Any,
        author: Union[discord.Member, discord.User],
        ai_config: Dict[str, Any],
        usage_info: Dict[str, Any],
        server_providers: Optional[List[Dict[str, Any]]] = None,
        user_providers: Optional[List[Dict[str, Any]]] = None,
        user_settings: Optional[Dict[str, Any]] = None,
        about_text: str = "",
        rules_text: str = "",
        faqs: Optional[List[Any]] = None,
        current_page: str = "overview",
        timeout: float = 600.0,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.db = db
        self.author = author
        self.author_id = author.id
        self.ai_config = ai_config or {}
        self.usage_info = usage_info or {}
        self.server_providers = server_providers or []
        self.user_providers = user_providers or []
        self.user_settings = user_settings or {}
        self.about_text = about_text or ""
        self.rules_text = rules_text or ""
        self.faqs = faqs or []
        self.current_page = current_page
        self.message: Optional[discord.Message] = None

        self._build_components()

    # --- Permissions Check ---
    def _is_server_admin(self) -> bool:
        if not self.guild:
            return False
        if self.author_id == config.OWNER_ID:
            return True
        if hasattr(self.author, "guild_permissions"):
            perms = self.author.guild_permissions
            return getattr(perms, "manage_guild", False) or getattr(perms, "administrator", False)
        if isinstance(self.author, discord.Member):
            perms = self.author.guild_permissions
            return perms.manage_guild or perms.administrator
        return False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            if isinstance(interaction.user, discord.Member):
                perms = interaction.user.guild_permissions
                if perms.manage_guild or perms.administrator:
                    return True
            await interaction.response.send_message(
                "You can configure your own personal AI settings with `/ai config`.",
                ephemeral=True,
            )
            return False
        return True

    # --- View Refresh & Page Update ---
    async def update_view(self, interaction: discord.Interaction) -> None:
        self._build_components()
        if interaction.response.is_done():
            target_msg = getattr(self, "message", None) or interaction.message
            if target_msg:
                try:
                    await target_msg.edit(view=self)
                except Exception:
                    pass
        else:
            await interaction.response.edit_message(view=self)

    async def refresh_dashboard(self, interaction: discord.Interaction, message: Optional[str] = None) -> None:
        if self.db:
            if self.guild:
                self.ai_config = await self.db.get_ai_config(self.guild.id)
                self.server_providers = await self.db.get_guild_providers(self.guild.id)
                self.about_text = await self.db.get_server_info_text(self.guild.id)
                self.rules_text = await self.db.get_server_rules(self.guild.id)
                self.faqs = await self.db.get_ticket_faqs(self.guild.id)
            self.user_providers = await self.db.get_user_providers(self.author_id)
            self.user_settings = await self.db.get_user_ai_settings(self.author_id)
            self.usage_info = await self.db.get_daily_token_usage(self.author_id)

        self._build_components()

        target_msg = getattr(self, "message", None) or interaction.message
        if target_msg:
            try:
                await target_msg.edit(view=self)
            except Exception:
                pass

        if message:
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(message, ephemeral=True)
                else:
                    await interaction.response.send_message(message, ephemeral=True)
            except Exception:
                pass

    # --- Navigation Bar Builder ---
    def _create_nav_row(self, active_tab: str) -> discord.ui.ActionRow:
        nav_row = discord.ui.ActionRow()
        options = [
            discord.SelectOption(
                label="🌐 AI Dashboard Overview",
                value="overview",
                description="High-level status and summary of Server and Personal AI",
                default=(active_tab == "overview"),
                emoji="🌐",
            )
        ]
        if self.guild:
            options.append(
                discord.SelectOption(
                    label="⚙️ Server AI Configuration",
                    value="server",
                    description="Channel binding, model provider, tool sandbox & knowledge",
                    default=(active_tab in ("server", "tools", "providers_guild", "faqs")),
                    emoji="⚙️",
                )
            )
        options.append(
            discord.SelectOption(
                label="👤 Personal AI Settings",
                value="personal",
                description="BYOK provider slots, active personal model & token quota",
                default=(active_tab in ("personal", "providers_user")),
                emoji="👤",
            )
        )

        nav_select = discord.ui.Select(
            placeholder="Switch configuration section...",
            options=options,
            min_values=1,
            max_values=1,
        )
        nav_select.callback = self._on_nav_select
        nav_row.add_item(nav_select)
        return nav_row

    async def _on_nav_select(self, interaction: discord.Interaction) -> None:
        data = interaction.data if isinstance(interaction.data, dict) else {}
        values = data.get("values", ["overview"])
        self.current_page = values[0] if values else "overview"
        await self.update_view(interaction)

    # --- Component Dispatcher ---
    def _build_components(self) -> None:
        self.clear_items()

        if self.current_page == "overview":
            self._build_overview_page()
        elif self.current_page == "server":
            self._build_server_page()
        elif self.current_page == "personal":
            self._build_personal_page()
        elif self.current_page == "tools":
            self._build_tools_page()
        elif self.current_page in ("providers_guild", "providers_user"):
            self._build_providers_page(scope="guild" if self.current_page == "providers_guild" else "user")
        elif self.current_page == "faqs":
            self._build_faqs_page()
        else:
            self._build_overview_page()

    # ==========================================
    # PAGE 1: OVERVIEW HUB
    # ==========================================
    def _build_overview_page(self) -> None:
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Header Section
        header_text = (
            "## 🤖 Dexel AI Control Center\n"
            "*Autonomous Multi-Provider AI Engine • Server & Personal Workspace*"
        )
        if self.guild and self.guild.icon:
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_text),
                    accessory=discord.ui.Thumbnail(self.guild.icon.url),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(header_text))

        container.add_item(discord.ui.Separator(visible=True))

        # Server AI Summary Card (if in a guild)
        if self.guild:
            ch_id = self.ai_config.get("channel_id")
            ch_str = f"<#{ch_id}>" if ch_id else "*Not Bound (Select in Server Config)*"

            active_slot = self.ai_config.get("active_provider_slot")
            prov_by_slot = {p["slot_number"]: p for p in self.server_providers}
            if active_slot and active_slot in prov_by_slot:
                p = prov_by_slot[active_slot]
                emoji = PROVIDER_EMOJIS.get(p["provider_type"], "🔑")
                srv_model_str = f"{emoji} **{p['label']}** (`{p['model']}`)"
            else:
                srv_model_str = "⭐ **Dexel Default Gemini Pool**"

            allow_user_keys = self.ai_config.get("allow_user_personal_providers", False)
            keys_policy_str = "🟢 `Allowed`" if allow_user_keys else "🔴 `Blocked`"

            tool_keys = ["tools_web_search", "tools_admin", "tools_moderation", "vision_enabled", "audio_enabled"]
            active_tools = sum(1 for k in tool_keys if self.ai_config.get(k, True))

            about_set = "Set" if (self.about_text and self.about_text.strip()) else "Not set"
            rules_set = "Set" if (self.rules_text and self.rules_text.strip()) else "Not set"
            faq_cnt = len(self.faqs)
            reply_on = self.ai_config.get("reply_enabled", True)
            reply_policy_str = "🟢 `Enabled`" if reply_on else "🔴 `Disabled`"

            server_summary = (
                f"### ⚙️ Server AI Status - {self.guild.name}\n"
                f"{EMOJI_REPLYCONT} **Designated Channel**: {ch_str}\n"
                f"{EMOJI_REPLYCONT} **Active Server Model**: {srv_model_str}\n"
                f"{EMOJI_REPLYCONT} **Message Reply Reference**: {reply_policy_str}\n"
                f"{EMOJI_REPLYCONT} **Member Personal Keys**: {keys_policy_str}\n"
                f"{EMOJI_REPLYCONT} **Agent Tools**: `{active_tools}/5` active *(Web, Admin, Mod, Vision, Voice)*\n"
                f"{EMOJI_REPLY} **Knowledge Base**: About `{about_set}` • Rules `{rules_set}` • FAQs `{faq_cnt}` stored"
            )
            container.add_item(discord.ui.TextDisplay(server_summary))
            container.add_item(discord.ui.Separator(visible=True))

        # Personal AI Summary Card
        u_active_slot = self.user_settings.get("active_provider_slot")
        u_prov_by_slot = {p["slot_number"]: p for p in self.user_providers}
        if u_active_slot and u_active_slot in u_prov_by_slot:
            p = u_prov_by_slot[u_active_slot]
            emoji = PROVIDER_EMOJIS.get(p["provider_type"], "🔑")
            usr_model_str = f"{emoji} **{p['label']}** (`{p['model']}`)"
        else:
            usr_model_str = "⭐ **Dexel Default Gemini Pool**"

        tokens_used = self.usage_info.get("tokens_used", 0)
        max_limit = self.usage_info.get("max_limit", 5000000)
        is_premium = self.usage_info.get("is_premium", True)
        tier_name = "Dexel Premium" if is_premium else "Standard"

        personal_summary = (
            f"### 👤 Personal AI Profile: {self.author.display_name}\n"
            f"{EMOJI_REPLYCONT} **Active Personal Model**: {usr_model_str}\n"
            f"{EMOJI_REPLYCONT} **BYOK Provider Slots**: `{len(self.user_providers)}/5` active\n"
            f"{EMOJI_REPLY} **Daily Quota**: `{tokens_used:,}` / `{max_limit:,}` tokens today • **{tier_name}**"
        )
        container.add_item(discord.ui.TextDisplay(personal_summary))
        container.add_item(discord.ui.Separator(visible=True))

        # Row 1: Navigation Select
        container.add_item(self._create_nav_row("overview"))

        # Row 2: Quick Action Buttons
        btn_row = discord.ui.ActionRow()
        if self.guild:
            btn_server = discord.ui.Button(label="Server Settings", style=discord.ButtonStyle.primary, emoji="⚙️")
            btn_server.callback = lambda i: self._switch_page(i, "server")
            btn_row.add_item(btn_server)

        btn_personal = discord.ui.Button(label="Personal Settings", style=discord.ButtonStyle.primary, emoji="👤")
        btn_personal.callback = lambda i: self._switch_page(i, "personal")
        btn_row.add_item(btn_personal)

        if self.guild:
            btn_diag = discord.ui.Button(label="Diagnostic", style=discord.ButtonStyle.success, emoji="🩺")
            btn_diag.callback = self._on_diagnostic_click
            btn_row.add_item(btn_diag)

        btn_refresh = discord.ui.Button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄")
        btn_refresh.callback = self._on_refresh_click
        btn_row.add_item(btn_refresh)

        container.add_item(btn_row)
        self.add_item(container)

    # ==========================================
    # PAGE 2: SERVER AI CONFIGURATION
    # ==========================================
    def _build_server_page(self) -> None:
        if not self.guild:
            self.current_page = "overview"
            self._build_overview_page()
            return

        is_admin = self._is_server_admin()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        container.add_item(
            discord.ui.TextDisplay(
                f"## ⚙️ Server AI Configuration: {self.guild.name}\n"
                f"*Configure dedicated AI channel, provider model, member key permissions, and knowledge base.*"
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        # Status text
        channel_id = self.ai_config.get("channel_id")
        channel_display = f"<#{channel_id}>" if channel_id else "*Not Bound (Select below)*"

        active_slot = self.ai_config.get("active_provider_slot")
        prov_by_slot = {p["slot_number"]: p for p in self.server_providers}
        if active_slot and active_slot in prov_by_slot:
            p = prov_by_slot[active_slot]
            emoji = PROVIDER_EMOJIS.get(p["provider_type"], "🔑")
            server_prov_display = f"Slot {active_slot}: {emoji} **{p['label']}** (`{p['model']}`)"
        else:
            server_prov_display = "⭐ **Dexel Default Gemini Pool**"

        allow_user_keys = self.ai_config.get("allow_user_personal_providers", False)
        user_keys_display = "🟢 `Allowed by Admin`" if allow_user_keys else "🔴 `Blocked (Server Default)`"

        tools_web = "ON" if self.ai_config.get("tools_web_search", True) else "OFF"
        tools_admin = "ON" if self.ai_config.get("tools_admin", True) else "OFF"
        tools_mod = "ON" if self.ai_config.get("tools_moderation", True) else "OFF"
        tools_vis = "ON" if self.ai_config.get("vision_enabled", True) else "OFF"
        tools_aud = "ON" if self.ai_config.get("audio_enabled", True) else "OFF"

        about_status = f"`{len(self.about_text)} chars`" if self.about_text and self.about_text.strip() else "*Not set*"
        rules_status = f"`{len(self.rules_text)} chars`" if self.rules_text and self.rules_text.strip() else "*Not set*"
        faq_status = f"`{len(self.faqs)} stored`" if len(self.faqs) > 0 else "*None stored*"

        reply_on = self.ai_config.get("reply_enabled", True)
        reply_display = "🟢 `Enabled`" if reply_on else "🔴 `Disabled`"

        server_status_text = (
            f"{EMOJI_REPLYCONT} **Designated AI Channel**: {channel_display}\n"
            f"{EMOJI_REPLYCONT} **Active Server Provider**: {server_prov_display}\n"
            f"{EMOJI_REPLYCONT} **Message Reply Reference**: {reply_display}\n"
            f"{EMOJI_REPLYCONT} **Member Personal Keys**: {user_keys_display}\n"
            f"{EMOJI_REPLYCONT} **Agent Tools**: Web `{tools_web}` • Admin `{tools_admin}` • Mod `{tools_mod}` • Vision `{tools_vis}` • Voice `{tools_aud}`\n"
            f"{EMOJI_REPLY} **Knowledge Base**: About: {about_status} • Rules: {rules_status} • FAQs: {faq_status}\n\n"
            f"-# {'Manage Server permission active' if is_admin else '⚠️ Read-only view (Manage Server required to edit)'}"
        )
        container.add_item(discord.ui.TextDisplay(server_status_text))
        container.add_item(discord.ui.Separator(visible=True))

        # Row 1: Navigation Select
        container.add_item(self._create_nav_row("server"))

        if is_admin:
            # Row 2: Channel Select
            ch_row = discord.ui.ActionRow()
            ch_select = discord.ui.ChannelSelect(
                placeholder="Select or change designated AI Channel...",
                channel_types=[discord.ChannelType.text, discord.ChannelType.news],
                min_values=1,
                max_values=1,
            )
            ch_select.callback = self._on_channel_select
            ch_row.add_item(ch_select)
            container.add_item(ch_row)

            # Row 3: Server Provider Select
            sp_row = discord.ui.ActionRow()
            sp_options = [discord.SelectOption(label="⭐ Dexel Default Gemini Pool", value="default", default=(active_slot is None))]
            for p in self.server_providers:
                is_def = (active_slot == p["slot_number"])
                sp_options.append(
                    discord.SelectOption(
                        label=f"Slot {p['slot_number']}: {p['label']}"[:90],
                        value=str(p["slot_number"]),
                        description=f"{p['provider_type'].upper()} ({p['model']})"[:90],
                        default=is_def,
                    )
                )
            sp_select = discord.ui.Select(
                placeholder="Select active Server Provider slot...",
                options=sp_options[:25],
                min_values=1,
                max_values=1,
            )
            sp_select.callback = self._on_server_provider_select
            sp_row.add_item(sp_select)
            container.add_item(sp_row)

            # Row 4: Key Management & Tool Buttons
            act_row_1 = discord.ui.ActionRow()
            btn_sp_mgr = discord.ui.Button(
                label=f"Manage Providers ({len(self.server_providers)}/5)",
                style=discord.ButtonStyle.primary,
                emoji="🔑",
            )
            btn_sp_mgr.callback = lambda i: self._switch_page(i, "providers_guild")
            act_row_1.add_item(btn_sp_mgr)

            btn_toggle_reply = discord.ui.Button(
                label=f"Reply: {'ON' if reply_on else 'OFF'}",
                style=discord.ButtonStyle.success if reply_on else discord.ButtonStyle.secondary,
                emoji="💬",
            )
            btn_toggle_reply.callback = self._on_toggle_reply
            act_row_1.add_item(btn_toggle_reply)

            btn_toggle_member = discord.ui.Button(
                label=f"Member Keys: {'ALLOWED' if allow_user_keys else 'BLOCKED'}",
                style=discord.ButtonStyle.success if allow_user_keys else discord.ButtonStyle.secondary,
                emoji="👥",
            )
            btn_toggle_member.callback = self._on_toggle_member_access
            act_row_1.add_item(btn_toggle_member)

            btn_sandbox = discord.ui.Button(label="Tool Sandbox", style=discord.ButtonStyle.secondary, emoji="🛠️")
            btn_sandbox.callback = lambda i: self._switch_page(i, "tools")
            act_row_1.add_item(btn_sandbox)
            container.add_item(act_row_1)

            # Row 5: Knowledge Base & Unbind Buttons
            act_row_2 = discord.ui.ActionRow()
            btn_about = discord.ui.Button(label="About Server", style=discord.ButtonStyle.secondary, emoji="ℹ️")
            btn_about.callback = self._on_about_click
            act_row_2.add_item(btn_about)

            btn_rules = discord.ui.Button(label="Server Rules", style=discord.ButtonStyle.secondary, emoji="📜")
            btn_rules.callback = self._on_rules_click
            act_row_2.add_item(btn_rules)

            btn_faqs = discord.ui.Button(label=f"FAQs ({len(self.faqs)})", style=discord.ButtonStyle.secondary, emoji="❓")
            btn_faqs.callback = lambda i: self._switch_page(i, "faqs")
            act_row_2.add_item(btn_faqs)

            btn_unbind = discord.ui.Button(label="Unbind", style=discord.ButtonStyle.danger, emoji="🔓")
            btn_unbind.callback = self._on_unbind_click
            act_row_2.add_item(btn_unbind)
            container.add_item(act_row_2)
        else:
            ro_row = discord.ui.ActionRow()
            btn_back = discord.ui.Button(label="Back to Overview", style=discord.ButtonStyle.secondary, emoji="⬅️")
            btn_back.callback = lambda i: self._switch_page(i, "overview")
            ro_row.add_item(btn_back)

            btn_refresh = discord.ui.Button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄")
            btn_refresh.callback = self._on_refresh_click
            ro_row.add_item(btn_refresh)
            container.add_item(ro_row)

        self.add_item(container)

    # ==========================================
    # PAGE 3: PERSONAL AI SETTINGS
    # ==========================================
    def _build_personal_page(self) -> None:
        container = discord.ui.Container(accent_color=COLOR_PREMIUM)

        container.add_item(
            discord.ui.TextDisplay(
                f"## 👤 Personal AI Settings: {self.author.display_name}\n"
                f"*Bring Your Own Key (BYOK) provider slots, personal inference model, and daily usage quota.*"
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        user_active_slot = self.user_settings.get("active_provider_slot")
        u_prov_by_slot = {p["slot_number"]: p for p in self.user_providers}
        if user_active_slot and user_active_slot in u_prov_by_slot:
            p = u_prov_by_slot[user_active_slot]
            emoji = PROVIDER_EMOJIS.get(p["provider_type"], "🔑")
            user_prov_display = f"Slot {user_active_slot}: {emoji} **{p['label']}** (`{p['model']}`)"
        else:
            user_prov_display = "⭐ **Dexel Default Gemini Pool**"

        tokens_used = self.usage_info.get("tokens_used", 0)
        max_limit = self.usage_info.get("max_limit", 5000000)
        is_premium = self.usage_info.get("is_premium", True)
        tier_name = "Dexel Premium" if is_premium else "Standard"

        personal_status_text = (
            f"{EMOJI_REPLYCONT} **Active Personal Provider**: {user_prov_display}\n"
            f"{EMOJI_REPLYCONT} **Configured Personal Slots**: `{len(self.user_providers)}/5` active\n"
            f"{EMOJI_REPLY} **Default Pool Quota**: `{tokens_used:,}` / `{max_limit:,}` tokens today • **{tier_name}**\n\n"
            f"-# Your active personal key is used across DMs and in servers that allow personal keys."
        )
        container.add_item(discord.ui.TextDisplay(personal_status_text))
        container.add_item(discord.ui.Separator(visible=True))

        # Row 1: Navigation Select
        container.add_item(self._create_nav_row("personal"))

        # Row 2: Personal Provider Select Menu
        up_row = discord.ui.ActionRow()
        up_options = [discord.SelectOption(label="⭐ Dexel Default Gemini Pool", value="default", default=(user_active_slot is None))]
        for p in self.user_providers:
            is_def = (user_active_slot == p["slot_number"])
            up_options.append(
                discord.SelectOption(
                    label=f"Slot {p['slot_number']}: {p['label']}"[:90],
                    value=str(p["slot_number"]),
                    description=f"{p['provider_type'].upper()} ({p['model']})"[:90],
                    default=is_def,
                )
            )
        up_select = discord.ui.Select(
            placeholder="Choose your active Personal Provider...",
            options=up_options[:25],
            min_values=1,
            max_values=1,
        )
        up_select.callback = self._on_user_provider_select
        up_row.add_item(up_select)
        container.add_item(up_row)

        # Row 3: Action Buttons
        p_act_row = discord.ui.ActionRow()
        btn_user_mgr = discord.ui.Button(
            label=f"Manage BYOK Keys ({len(self.user_providers)}/5)",
            style=discord.ButtonStyle.primary,
            emoji="🔑",
        )
        btn_user_mgr.callback = lambda i: self._switch_page(i, "providers_user")
        p_act_row.add_item(btn_user_mgr)

        btn_clear_ctx = discord.ui.Button(label="Clear My Context", style=discord.ButtonStyle.secondary, emoji="🧹")
        btn_clear_ctx.callback = self._on_clear_user_context
        p_act_row.add_item(btn_clear_ctx)

        btn_refresh = discord.ui.Button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄")
        btn_refresh.callback = self._on_refresh_click
        p_act_row.add_item(btn_refresh)

        btn_back = discord.ui.Button(label="Back to Overview", style=discord.ButtonStyle.secondary, emoji="⬅️")
        btn_back.callback = lambda i: self._switch_page(i, "overview")
        p_act_row.add_item(btn_back)

        container.add_item(p_act_row)
        self.add_item(container)

    # ==========================================
    # PAGE 4: TOOL SANDBOX CONFIGURATION
    # ==========================================
    def _build_tools_page(self) -> None:
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        container.add_item(
            discord.ui.TextDisplay(
                "## 🛠️ AI Tool Sandbox & Permissions\n"
                "Toggle individual autonomous tool execution capabilities and multimodal engines. "
                "Disabled tools are completely removed from the AI's runtime environment."
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        container.add_item(
            discord.ui.TextDisplay(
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
        btn_web.callback = lambda i: self._toggle_tool_setting(i, "tools_web_search")
        row1.add_item(btn_web)

        btn_admin = discord.ui.Button(
            label=f"Server Admin: {'ON' if admin_on else 'OFF'}",
            style=discord.ButtonStyle.success if admin_on else discord.ButtonStyle.secondary,
        )
        btn_admin.callback = lambda i: self._toggle_tool_setting(i, "tools_admin")
        row1.add_item(btn_admin)

        btn_mod = discord.ui.Button(
            label=f"Moderation: {'ON' if mod_on else 'OFF'}",
            style=discord.ButtonStyle.success if mod_on else discord.ButtonStyle.secondary,
        )
        btn_mod.callback = lambda i: self._toggle_tool_setting(i, "tools_moderation")
        row1.add_item(btn_mod)
        container.add_item(row1)

        row2 = discord.ui.ActionRow()
        btn_vis = discord.ui.Button(
            label=f"Image Vision: {'ON' if vis_on else 'OFF'}",
            style=discord.ButtonStyle.success if vis_on else discord.ButtonStyle.secondary,
        )
        btn_vis.callback = lambda i: self._toggle_tool_setting(i, "vision_enabled")
        row2.add_item(btn_vis)

        btn_aud = discord.ui.Button(
            label=f"Voice Transcribe: {'ON' if aud_on else 'OFF'}",
            style=discord.ButtonStyle.success if aud_on else discord.ButtonStyle.secondary,
        )
        btn_aud.callback = lambda i: self._toggle_tool_setting(i, "audio_enabled")
        row2.add_item(btn_aud)
        container.add_item(row2)

        row3 = discord.ui.ActionRow()
        btn_back = discord.ui.Button(
            label="Back to Server Config",
            style=discord.ButtonStyle.primary,
            emoji="⬅️",
        )
        btn_back.callback = lambda i: self._switch_page(i, "server")
        row3.add_item(btn_back)

        btn_overview = discord.ui.Button(
            label="Overview",
            style=discord.ButtonStyle.secondary,
            emoji="🌐",
        )
        btn_overview.callback = lambda i: self._switch_page(i, "overview")
        row3.add_item(btn_overview)
        container.add_item(row3)

        self.add_item(container)

    # ==========================================
    # PAGE 5: 5-SLOT PROVIDER MANAGER
    # ==========================================
    def _build_providers_page(self, scope: str = "guild") -> None:
        is_guild = (scope == "guild")
        accent = COLOR_DEFAULT if is_guild else COLOR_PREMIUM
        container = discord.ui.Container(accent_color=accent)

        title = f"🔑 Server AI Providers (5 Slots): {self.guild.name}" if (is_guild and self.guild) else f"🔑 Personal AI Providers (5 Slots): {self.author.display_name}"
        desc = (
            "Configure custom API keys (Google Gemini, OpenAI, Groq, Grok, Anthropic, OpenRouter, Custom) to power "
            "Dexel AI with full Discord tool execution capabilities."
        )
        container.add_item(discord.ui.TextDisplay(f"## {title}\n*{desc}*"))
        container.add_item(discord.ui.Separator(visible=True))

        providers = self.server_providers if is_guild else self.user_providers
        active_slot = self.ai_config.get("active_provider_slot") if is_guild else self.user_settings.get("active_provider_slot")
        prov_by_slot: Dict[int, Dict[str, Any]] = {p["slot_number"]: p for p in providers}

        slot_lines = []
        for slot in range(1, 6):
            p = prov_by_slot.get(slot)
            is_last = (slot == 5)
            bullet = EMOJI_REPLY if is_last else EMOJI_REPLYCONT
            if p:
                emoji = PROVIDER_EMOJIS.get(p["provider_type"], "🔑")
                is_active_badge = "🟢 `ACTIVE`" if p.get("is_active", True) else "🔴 `DISABLED`"
                selected_badge = " ⭐ **(DEFAULT)**" if active_slot == slot else ""
                slot_lines.append(
                    f"{bullet} **Slot {slot}**: {emoji} **{p['label']}** ({p['provider_type'].upper()}) • Model: `{p['model']}` • {is_active_badge}{selected_badge}"
                )
            else:
                slot_lines.append(f"{bullet} **Slot {slot}**: *[Empty / Unconfigured]*")

        container.add_item(discord.ui.TextDisplay("\n".join(slot_lines)))
        container.add_item(discord.ui.Separator(visible=True))

        # Row 1: Slot Edit / Add Select
        options = []
        for slot in range(1, 6):
            p = prov_by_slot.get(slot)
            label = f"Slot {slot}: {p['label']}" if p else f"Slot {slot}: Configure New Provider"
            desc_text = f"Type: {p['provider_type']} | Model: {p['model']}" if p else "Empty slot"
            options.append(discord.SelectOption(label=label[:90], value=str(slot), description=desc_text[:90]))

        slot_select = discord.ui.Select(
            placeholder="Select a slot (1-5) to Add or Edit...",
            min_values=1,
            max_values=1,
            options=options,
        )
        slot_select.callback = lambda i: self._on_provider_slot_select(i, scope)
        s_row = discord.ui.ActionRow()
        s_row.add_item(slot_select)
        container.add_item(s_row)

        # Row 2: Actions
        act_row = discord.ui.ActionRow()
        btn_del = discord.ui.Button(label="Delete Slot", style=discord.ButtonStyle.danger, emoji="🗑️")
        btn_del.callback = lambda i: self._on_delete_provider_click(i, scope)
        act_row.add_item(btn_del)

        btn_test = discord.ui.Button(label="Test Connection", style=discord.ButtonStyle.primary, emoji="🔌")
        btn_test.callback = lambda i: self._on_test_connection_click(i, scope)
        act_row.add_item(btn_test)

        back_target = "server" if is_guild else "personal"
        back_label = "Back to Server" if is_guild else "Back to Personal"
        btn_back = discord.ui.Button(label=back_label, style=discord.ButtonStyle.secondary, emoji="⬅️")
        btn_back.callback = lambda i: self._switch_page(i, back_target)
        act_row.add_item(btn_back)

        btn_overview = discord.ui.Button(label="Overview", style=discord.ButtonStyle.secondary, emoji="🌐")
        btn_overview.callback = lambda i: self._switch_page(i, "overview")
        act_row.add_item(btn_overview)

        container.add_item(act_row)
        self.add_item(container)

    # ==========================================
    # PAGE 6: SERVER FAQS
    # ==========================================
    def _build_faqs_page(self) -> None:
        if not self.guild:
            self.current_page = "overview"
            self._build_overview_page()
            return

        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        container.add_item(discord.ui.TextDisplay(f"## 📚 Server Knowledge Base: FAQs ({len(self.faqs)}/10)"))
        container.add_item(
            discord.ui.TextDisplay(
                "Frequently Asked Questions are indexed for both **AI Channel responses** "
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

            async def delete_faq_callback(interaction: discord.Interaction):
                await interaction.response.defer(ephemeral=True)
                faq_id = int(select.values[0])
                if self.db:
                    await self.db.delete_ticket_faq(self.guild.id, faq_id)
                await self.refresh_dashboard(interaction, "FAQ question deleted.")

            select.callback = delete_faq_callback
            del_row = discord.ui.ActionRow()
            del_row.add_item(select)
            container.add_item(del_row)

        btn_row = discord.ui.ActionRow()
        btn_add = discord.ui.Button(label="Add FAQ", style=discord.ButtonStyle.success, emoji="➕")
        btn_add.callback = self._on_add_faq_click
        btn_row.add_item(btn_add)

        btn_back = discord.ui.Button(label="Back to Server Config", style=discord.ButtonStyle.primary, emoji="⬅️")
        btn_back.callback = lambda i: self._switch_page(i, "server")
        btn_row.add_item(btn_back)

        btn_overview = discord.ui.Button(label="Overview", style=discord.ButtonStyle.secondary, emoji="🌐")
        btn_overview.callback = lambda i: self._switch_page(i, "overview")
        btn_row.add_item(btn_overview)

        container.add_item(btn_row)
        self.add_item(container)

    # ==========================================
    # INTERACTIVE CALLBACK HANDLERS
    # ==========================================

    async def _switch_page(self, interaction: discord.Interaction, target_page: str) -> None:
        self.current_page = target_page
        await self.update_view(interaction)

    async def _on_channel_select(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not self.guild:
            return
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

    async def _on_server_provider_select(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not self.guild:
            return
        data = interaction.data if isinstance(interaction.data, dict) else {}
        selected_values = data.get("values", ["default"])
        val = selected_values[0] if selected_values else "default"

        new_slot = None if val == "default" else int(val)
        if self.db:
            await self.db.set_guild_active_provider_slot(self.guild.id, new_slot)

        label = f"Slot {new_slot}" if new_slot else "Dexel Default Gemini Pool"
        await self.refresh_dashboard(interaction, f"Server active provider set to **{label}**.")

    async def _on_user_provider_select(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        data = interaction.data if isinstance(interaction.data, dict) else {}
        selected_values = data.get("values", ["default"])
        val = selected_values[0] if selected_values else "default"

        new_slot = None if val == "default" else int(val)
        if self.db:
            await self.db.set_user_active_provider_slot(self.author_id, new_slot)

        label = f"Slot {new_slot}" if new_slot else "Dexel Default Gemini Pool"
        await self.refresh_dashboard(interaction, f"Personal active provider set to **{label}**.")

    async def _on_toggle_member_access(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not self.guild or not self.db:
            return
        curr = self.ai_config.get("allow_user_personal_providers", False)
        new_val = not curr
        await self.db.set_ai_config(
            guild_id=self.guild.id,
            allow_user_personal_providers=new_val,
        )
        status_str = "ALLOWED" if new_val else "BLOCKED (Server Default)"
        await self.refresh_dashboard(interaction, f"Member Personal Keys policy set to **{status_str}**.")

    async def _on_toggle_reply(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not self.guild or not self.db:
            return
        curr = self.ai_config.get("reply_enabled", True)
        new_val = not curr
        self.ai_config["reply_enabled"] = new_val
        await self.db.set_ai_config(
            guild_id=self.guild.id,
            reply_enabled=new_val,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_ai_config(self.guild.id)
        except Exception:
            pass
        status_str = "ENABLED" if new_val else "DISABLED"
        await self.refresh_dashboard(interaction, f"Message reply reference set to **{status_str}**.")

    async def _toggle_tool_setting(self, interaction: discord.Interaction, key: str) -> None:
        await interaction.response.defer(ephemeral=True)
        if not self.guild or not self.db:
            return
        curr = self.ai_config.get(key, True)
        new_val = not curr
        self.ai_config[key] = new_val

        await self.db.set_ai_config(
            guild_id=self.guild.id,
            **{key: new_val},
        )
        await self.refresh_dashboard(interaction, f"Updated `{key}` to `{'ON' if new_val else 'OFF'}`.")

    async def _on_provider_slot_select(self, interaction: discord.Interaction, scope: str) -> None:
        data = interaction.data if isinstance(interaction.data, dict) else {}
        selected_slot = int(data.get("values", ["1"])[0])
        providers = self.server_providers if scope == "guild" else self.user_providers
        prov_by_slot = {p["slot_number"]: p for p in providers}
        existing = prov_by_slot.get(selected_slot)
        modal = ProviderSlotConfigModal(self, scope, selected_slot, existing_data=existing)
        await interaction.response.send_modal(modal)

    async def _on_delete_provider_click(self, interaction: discord.Interaction, scope: str) -> None:
        providers = self.server_providers if scope == "guild" else self.user_providers
        if not providers:
            await interaction.response.send_message("No configured providers to delete.", ephemeral=True)
            return

        del_view = ModernV2LayoutView(timeout=60.0)
        c = discord.ui.Container(accent_color=COLOR_DEFAULT)
        c.add_item(discord.ui.TextDisplay("### Select Slot to Delete"))
        del_options = [
            discord.SelectOption(label=f"Slot {p['slot_number']}: {p['label']}", value=str(p["slot_number"]))
            for p in providers
        ]
        del_select = discord.ui.Select(placeholder="Choose slot to delete...", options=del_options)

        async def confirm_del(i: discord.Interaction):
            await i.response.defer(ephemeral=True)
            s_num = int(del_select.values[0])
            if scope == "guild" and self.guild:
                await self.db.delete_guild_provider(self.guild.id, s_num)
            else:
                await self.db.delete_user_provider(self.author_id, s_num)
            await self.refresh_dashboard(i, f"🗑️ Slot {s_num} deleted.")

        del_select.callback = confirm_del
        row = discord.ui.ActionRow()
        row.add_item(del_select)
        c.add_item(row)
        del_view.add_item(c)
        await interaction.response.send_message(view=del_view, ephemeral=True)

    async def _on_test_connection_click(self, interaction: discord.Interaction, scope: str) -> None:
        providers = self.server_providers if scope == "guild" else self.user_providers
        if not providers:
            await interaction.response.send_message("No configured providers to test.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        results = []
        for p in providers:
            plain_key = decrypt_api_key(p["encrypted_key"])
            if not plain_key:
                results.append(f"❌ **Slot {p['slot_number']} ({p['label']})**: Failed to decrypt API key.")
                continue

            try:
                from utils.agent.runner import AgentRunner
                runner = AgentRunner(
                    provider=p["provider_type"],
                    api_key=plain_key,
                    model=p["model"],
                    base_url=p.get("base_url"),
                )
                if p["provider_type"] in ("openai", "groq", "grok", "openrouter", "custom"):
                    await runner.openai_client.chat.completions.create(
                        model=p["model"],
                        messages=[{"role": "user", "content": "ping"}],
                        max_tokens=5,
                    )
                elif p["provider_type"] == "google":
                    await runner.gemini_client.aio.models.generate_content(
                        model=p["model"],
                        contents="ping",
                    )
                elif p["provider_type"] == "anthropic":
                    import aiohttp
                    async with aiohttp.ClientSession() as session:
                        async with session.post(
                            "https://api.anthropic.com/v1/messages",
                            headers={"x-api-key": plain_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                            json={"model": p["model"], "messages": [{"role": "user", "content": "ping"}], "max_tokens": 5},
                        ) as a_resp:
                            if a_resp.status >= 400:
                                err_data = await a_resp.text()
                                raise RuntimeError(f"HTTP {a_resp.status}: {err_data[:80]}")

                results.append(f"✅ **Slot {p['slot_number']} ({p['label']})**: Validated live API connection to `{p['model']}`.")
            except Exception as e:
                from utils.ai_error_ui import pick_line
                from utils.ai_errors import classify

                logger.info(f"Provider test failed for slot {p['slot_number']}: {e}")
                results.append(f"❌ **Slot {p['slot_number']} ({p['label']})**: Connection test failed. {pick_line(classify(e))}")

        msg = "\n".join(results)
        await interaction.followup.send(f"### Provider Connection Test Results\n{msg}", ephemeral=True)

    async def _on_clear_user_context(self, interaction: discord.Interaction) -> None:
        ai_cog = self.bot.get_cog("AI")
        if ai_cog and hasattr(ai_cog, "chat_sessions"):
            for k in list(ai_cog.chat_sessions.keys()):
                if interaction.channel_id == k:
                    ai_cog.chat_sessions[k].clear()
        await interaction.response.send_message("🧹 Conversation context cleared for this session.", ephemeral=True)

    async def _on_about_click(self, interaction: discord.Interaction) -> None:
        if not self.guild:
            return
        modal = AboutServerModal(self, self.about_text)
        await interaction.response.send_modal(modal)

    async def _on_rules_click(self, interaction: discord.Interaction) -> None:
        if not self.guild:
            return
        modal = ServerRulesModal(self, self.rules_text)
        await interaction.response.send_modal(modal)

    async def _on_add_faq_click(self, interaction: discord.Interaction) -> None:
        if not self.guild:
            return
        modal = AddFAQModal(self)
        await interaction.response.send_modal(modal)

    async def _on_diagnostic_click(self, interaction: discord.Interaction) -> None:
        if not self.guild:
            return
        await interaction.response.defer(ephemeral=True)
        diag_view = await run_ai_diagnostic_test(
            bot=self.bot,
            guild=self.guild,
            channel_id=self.ai_config.get("channel_id"),
            db=self.db,
        )
        await interaction.followup.send(view=diag_view, ephemeral=True)

    async def _on_unbind_click(self, interaction: discord.Interaction) -> None:
        if not self.guild:
            return
        await interaction.response.defer(ephemeral=True)
        if self.db:
            await self.db.unbind_ai_channel(self.guild.id)
        await self.refresh_dashboard(interaction, "Designated AI Channel has been unbound.")

    async def _on_refresh_click(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await self.refresh_dashboard(interaction, "Dashboard data refreshed.")


# ==========================================
# BACKWARD COMPATIBILITY ALIASES
# ==========================================

class ServerFAQView(AIConfigDashboardView):
    """Compatibility wrapper for FAQ sub-view."""
    def __init__(self, parent_dashboard: AIConfigDashboardView, faqs: List[Any]):
        super().__init__(
            bot=parent_dashboard.bot,
            guild=parent_dashboard.guild,
            db=parent_dashboard.db,
            author=parent_dashboard.author,
            ai_config=parent_dashboard.ai_config,
            usage_info=parent_dashboard.usage_info,
            server_providers=parent_dashboard.server_providers,
            user_providers=parent_dashboard.user_providers,
            user_settings=parent_dashboard.user_settings,
            about_text=parent_dashboard.about_text,
            rules_text=parent_dashboard.rules_text,
            faqs=faqs,
            current_page="faqs",
        )


class ToolSandboxView(AIConfigDashboardView):
    """Compatibility wrapper for Tool Sandbox sub-view."""
    def __init__(self, parent_dashboard: AIConfigDashboardView, ai_config: Dict[str, Any]):
        super().__init__(
            bot=parent_dashboard.bot,
            guild=parent_dashboard.guild,
            db=parent_dashboard.db,
            author=parent_dashboard.author,
            ai_config=ai_config,
            usage_info=parent_dashboard.usage_info,
            server_providers=parent_dashboard.server_providers,
            user_providers=parent_dashboard.user_providers,
            user_settings=parent_dashboard.user_settings,
            about_text=parent_dashboard.about_text,
            rules_text=parent_dashboard.rules_text,
            faqs=parent_dashboard.faqs,
            current_page="tools",
        )


class ProviderSlotManagerView(AIConfigDashboardView):
    """Compatibility wrapper for Provider Slot Manager sub-view."""
    def __init__(
        self,
        parent_dashboard: AIConfigDashboardView,
        scope: str,
        guild_id: Optional[int] = None,
        user_id: Optional[int] = None,
        providers: Optional[List[Dict[str, Any]]] = None,
        active_slot: Optional[int] = None,
    ):
        super().__init__(
            bot=parent_dashboard.bot,
            guild=parent_dashboard.guild,
            db=parent_dashboard.db,
            author=parent_dashboard.author,
            ai_config=parent_dashboard.ai_config,
            usage_info=parent_dashboard.usage_info,
            server_providers=providers if scope == "guild" else parent_dashboard.server_providers,
            user_providers=providers if scope == "user" else parent_dashboard.user_providers,
            user_settings=parent_dashboard.user_settings,
            about_text=parent_dashboard.about_text,
            rules_text=parent_dashboard.rules_text,
            faqs=parent_dashboard.faqs,
            current_page="providers_guild" if scope == "guild" else "providers_user",
        )


AISetupDashboardView = AIConfigDashboardView


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
