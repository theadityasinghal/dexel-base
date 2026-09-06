import asyncio
import logging
import re
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import List, Optional, Tuple, Union, Any, Dict

import discord
from discord import app_commands
from discord.ext import commands, tasks
from google.genai import types

from config import config
from utils.agent import AgentRunner, ToolContext
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.llm import LLMHelper, build_server_info_prompt
from utils.rules_helper import RulesManagementView
import hyperparams
from utils.ui import COLOR_DEFAULT, ModernV2LayoutView, create_v2_card_view

logger = logging.getLogger("dexel.tickets")

VALID_MSG_TYPES = {discord.MessageType.default, discord.MessageType.reply}
ROUGH_TOKEN_LIMIT = 50_000


def parse_duration(value: str) -> Optional[int]:
    """Convert duration string like 30s, 5m, 1h to seconds. Returns None if invalid."""
    match = re.fullmatch(r"(\d+)\s*(s|m|h)", value.strip().lower())
    if not match:
        return None
    amount, unit = int(match.group(1)), match.group(2)
    multiplier = {"s": 1, "m": 60, "h": 3600}[unit]
    return amount * multiplier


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
    """Format messages from oldest to newest into structured transcript lines, preserving user inquiries, bot/AI answers, and opening modal reason embeds."""
    lines: List[str] = []
    for msg in messages:
        if msg.type not in VALID_MSG_TYPES:
            continue

        # Skip system closing/progress status messages
        if "Generating summary transcript" in (msg.content or "") or "Ticket automatically closing" in (msg.content or ""):
            continue

        content_parts: List[str] = []
        if msg.content and msg.content.strip():
            content_parts.append(msg.content.strip())

        # Extract text from embeds (especially welcome embed with initial Reason for Ticket)
        for emb in msg.embeds:
            emb_snippets: List[str] = []
            if emb.title and "Ticket Summary" not in emb.title:
                emb_snippets.append(f"[{emb.title}]")
            if emb.description:
                emb_snippets.append(emb.description)
            for field in emb.fields:
                emb_snippets.append(f"{field.name}: {field.value}")
            if emb_snippets:
                content_parts.append(" | ".join(emb_snippets))

        if msg.attachments:
            names = ", ".join(a.filename for a in msg.attachments)
            content_parts.append(f"[attachment: {names}]")

        content = " ".join(content_parts).strip()
        if not content:
            continue

        if msg.reference and msg.type == discord.MessageType.reply:
            content = f"[replying to msg id {msg.reference.message_id}] " + content

        author_label = msg.author.display_name
        if msg.author.bot:
            author_label += " (Bot/AI)"

        time_str = relative_time(msg.created_at)
        lines.append(f"[{time_str}] {author_label} ({msg.author.id}): {content}")

    return "\n".join(lines)


def split_discord_message(text: str, max_chars: int = 1900) -> List[str]:
    """Splits long AI markdown text into safe chunks (<2000 chars) while preserving code fence integrity."""
    if not text or len(text) <= max_chars:
        return [text] if text else []

    chunks: List[str] = []
    lines = text.split("\n")
    current_chunk: List[str] = []
    current_length = 0
    in_code_block = False
    code_lang = ""

    for line in lines:
        stripped = line.strip()
        is_fence = stripped.startswith("```")

        projected_len = current_length + len(line) + 1 + (4 if in_code_block else 0)
        if projected_len > max_chars and current_chunk:
            if in_code_block:
                current_chunk.append("```")
            chunks.append("\n".join(current_chunk))

            current_chunk = []
            if in_code_block:
                current_chunk.append(f"```{code_lang}")
                current_length = len(current_chunk[0]) + 1
            else:
                current_length = 0

        current_chunk.append(line)
        current_length += len(line) + 1

        if is_fence:
            if in_code_block:
                in_code_block = False
                code_lang = ""
            else:
                in_code_block = True
                code_lang = stripped[3:].strip()

    if current_chunk:
        chunks.append("\n".join(current_chunk))

    return chunks


def build_ticket_system_prompt(
    guild: Optional[discord.Guild],
    user: Optional[Union[discord.User, discord.Member]],
    server_info: str = "",
    custom_prompt: str = "",
) -> str:
    """Builds the comprehensive system instruction for the ReAct Ticket Support Agent."""
    base = (
        "You are Dexel's autonomous AI Support Agent, assisting a user directly within a private Discord support ticket.\n"
        "Your goal is to provide accurate, helpful, polite, and concise support to resolve the user's inquiry.\n\n"
        "Key Operating Guidelines:\n"
        "1. Be concise, direct, and helpful. Format your responses with clean Markdown.\n"
        "2. You have access to tools. Use `search_faq` to check server documentation/FAQs, `get_ticket_info` to inspect ticket details, `get_member_info` to inspect user profiles, etc.\n"
        "3. **Staff Escalation**: If the user explicitly asks to speak to human staff/admins, or if you cannot solve their inquiry, invoke the `call_staff` tool. This will notify human staff and pause AI responses.\n"
        "4. **Closing Tickets**: If the user explicitly asks to close, delete, or resolve the ticket (e.g. 'close ticket', 'issue resolved, close it'), invoke the `close_ticket` tool.\n"
        "5. Always maintain a professional and courteous tone."
    )
    parts = [base]
    if server_info:
        parts.append(f"\n[SERVER CONTEXT]\n{server_info}")
    if custom_prompt:
        parts.append(f"\n[SERVER CUSTOM SUPPORT GUIDELINES]\n{custom_prompt}")
    if guild:
        parts.append(f"\nCurrent Server: {guild.name} (ID: {guild.id})")
    if user:
        parts.append(f"Ticket User: {user.display_name} (ID: {user.id})")
    return "\n".join(parts)


def reconstruct_ticket_history(messages: List[discord.Message], bot_id: int) -> List[types.Content]:
    """Reconstructs types.Content turns from Discord channel messages for multi-turn ReAct reasoning."""
    raw_turns: List[Tuple[str, str]] = []
    for msg in messages:
        if not msg.content or msg.content.startswith("/"):
            continue
        if msg.author.id == bot_id:
            role = "model"
        else:
            role = "user"
        raw_turns.append((role, msg.clean_content or msg.content))

    contents: List[types.Content] = []
    for role, text in raw_turns:
        if not contents and role != "user":
            continue
        if contents and contents[-1].role == role:
            prev_parts = list(contents[-1].parts or [])
            prev_parts.append(types.Part.from_text(text="\n" + text))
            contents[-1] = types.Content(role=role, parts=prev_parts)
        else:
            contents.append(types.Content(role=role, parts=[types.Part.from_text(text=text)]))

    return contents


class TicketReasonModal(discord.ui.Modal, title="Open Support Ticket"):
    reason = discord.ui.TextInput(
        label="Reason for Ticket / Inquiry",
        style=discord.TextStyle.paragraph,
        placeholder="Please describe your issue, question, or inquiry in detail...",
        max_length=1000,
        required=True,
    )

    def __init__(self, bot: commands.Bot, cfg: dict) -> None:
        super().__init__()
        self.bot = bot
        self.cfg = cfg

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild or not self.bot.db_manager:
            return

        category = interaction.guild.get_channel(self.cfg["category_id"])
        if not isinstance(category, discord.CategoryChannel):
            try:
                category = await interaction.guild.fetch_channel(self.cfg["category_id"])
            except (discord.NotFound, discord.Forbidden):
                category = None
            except discord.HTTPException:
                category = None

        if not isinstance(category, discord.CategoryChannel):
            await self.bot.db_manager.update_ticket_config(interaction.guild.id, category_id=None)
            await interaction.followup.send(
                "❌ The configured ticket category channel was not found or inaccessible. Configuration cleared.",
                ephemeral=True,
            )
            return

        # Prepare channel permissions
        staff_role = interaction.guild.get_role(self.cfg["staff_role_id"]) if self.cfg.get("staff_role_id") else None

        overwrites = {
            interaction.guild.default_role: discord.PermissionOverwrite(read_messages=False),
            interaction.user: discord.PermissionOverwrite(
                read_messages=True, send_messages=True, attach_files=True, embed_links=True
            ),
            interaction.guild.me: discord.PermissionOverwrite(
                read_messages=True, send_messages=True, manage_channels=True, manage_messages=True
            ),
        }
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(
                read_messages=True, send_messages=True, manage_messages=True, attach_files=True
            )

        channel_name = f"ticket-{interaction.user.name[:12]}-{interaction.user.discriminator}"
        if interaction.user.discriminator == "0":
            channel_name = f"ticket-{interaction.user.name[:18]}"

        try:
            ticket_channel = await category.create_text_channel(
                name=channel_name,
                overwrites=overwrites,
                reason=f"Ticket created by {interaction.user}",
            )
        except discord.Forbidden:
            await interaction.followup.send("Missing permissions to create channels.", ephemeral=True)
            return

        await self.bot.db_manager.create_ticket(
            guild_id=interaction.guild.id,
            channel_id=ticket_channel.id,
            user_id=interaction.user.id,
            ai_active=self.cfg["ai_enabled"],
        )

        title = self.cfg["embed_title"] or "Support Ticket"
        desc = self.cfg["embed_description"] or "Welcome! A staff member or AI assistant will assist you shortly."

        control_view = TicketControlView(
            self.bot,
            ticket_channel.id,
            self.cfg["ai_enabled"],
            welcome_title=title,
            welcome_desc=desc,
            reason=self.reason.value,
            creator_id=interaction.user.id,
        )
        await ticket_channel.send(
            content=f"Welcome {interaction.user.mention}! Your ticket has been opened.",
            view=control_view,
        )

        await interaction.followup.send(
            f"Ticket created successfully! Head over to {ticket_channel.mention}.", ephemeral=True
        )

        if self.cfg["ai_enabled"]:
            server_ctx = await build_server_info_prompt(self.bot.db_manager, interaction.guild)
            sys_prompt = build_ticket_system_prompt(
                guild=interaction.guild,
                user=interaction.user,
                server_info=server_ctx,
                custom_prompt=self.cfg.get("ai_system_prompt", ""),
            )

            ctx = ToolContext(
                bot=self.bot,
                guild=interaction.guild,
                channel=ticket_channel,
                author=interaction.user,
                interaction=interaction,
                db=self.bot.db_manager,
            )

            async with ticket_channel.typing():
                try:
                    cog = self.bot.get_cog("Tickets") or self.bot.get_cog("ticket")
                    agent = getattr(cog, "agent", None) or AgentRunner()
                    response_text, tokens, updated_history = await agent.run(
                        ctx=ctx,
                        user_prompt=self.reason.value,
                        system_instruction=sys_prompt,
                        allowed_categories=["support"],
                    )
                    if response_text:
                        for chunk in [response_text[i:i+1900] for i in range(0, len(response_text), 1900)]:
                            await ticket_channel.send(chunk)
                except Exception as e:
                    logger.error(f"Failed to generate opening ReAct AI response: {e}")

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in TicketReasonModal: {error}", exc_info=error)
        try:
            msg = "An error occurred while creating your support ticket. Please try again or contact an administrator."
            if not interaction.response.is_done():
                await interaction.response.send_message(msg, ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
        except Exception:
            pass


class TicketPanelView(ModernV2LayoutView):
    """Persistent Components V2 view for the main ticket creation panel message."""

    def __init__(
        self,
        bot: commands.Bot,
        embed_title: str = "Support Ticket",
        embed_description: str = "Click the button below to open a ticket.",
        embed_color: int = COLOR_DEFAULT,
    ) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.embed_title = embed_title
        self.embed_description = embed_description
        self.embed_color = embed_color
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=self.embed_color or COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay(f"## {self.embed_title}"))
        container.add_item(discord.ui.TextDisplay(f"{self.embed_description}\n\n*Click the button below to open a ticket.*"))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        btn = discord.ui.Button(
            label="Create Ticket",
            style=discord.ButtonStyle.primary,
            custom_id="ticket_panel_create_btn",
            emoji="🎫",
        )
        btn.callback = self.create_ticket_btn
        row.add_item(btn)
        container.add_item(row)
        container.add_item(discord.ui.TextDisplay("-# Powered by Dexel Ticketing"))
        self.add_item(container)

    async def create_ticket_btn(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not self.bot.db_manager:
            await interaction.response.send_message("Database or guild context unavailable.", ephemeral=True)
            return

        cfg = await self.bot.db_manager.get_ticket_config(interaction.guild.id)
        if not cfg:
            await interaction.response.send_message("Ticketing system is not configured yet.", ephemeral=True)
            return

        await interaction.response.send_modal(TicketReasonModal(self.bot, cfg))


class TicketControlView(ModernV2LayoutView):
    """Persistent Components V2 view attached inside active ticket channels."""

    def __init__(
        self,
        bot: commands.Bot,
        channel_id: int = 0,
        ai_active: bool = True,
        welcome_title: str = "Support Ticket",
        welcome_desc: str = "",
        reason: str = "",
        creator_id: int = 0,
    ) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.channel_id = channel_id
        self.ai_active = ai_active
        self.welcome_title = welcome_title
        self.welcome_desc = welcome_desc
        self.reason = reason
        self.creator_id = creator_id
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay(f"## {self.welcome_title}"))
        if self.welcome_desc:
            container.add_item(discord.ui.TextDisplay(self.welcome_desc))
        if self.reason:
            container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay(f"**Reason for Ticket**:\n{self.reason}"))

        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        close_btn = discord.ui.Button(
            label="Close Ticket",
            style=discord.ButtonStyle.danger,
            custom_id="ticket_control_close_btn",
            emoji="🔒",
        )
        close_btn.callback = self.close_ticket_btn
        row.add_item(close_btn)

        if self.ai_active:
            call_btn = discord.ui.Button(
                label="Call Staff",
                style=discord.ButtonStyle.secondary,
                custom_id="ticket_control_call_staff_btn",
                emoji="🙋",
            )
            call_btn.callback = self.call_staff_btn
            row.add_item(call_btn)

        container.add_item(row)
        if self.creator_id:
            container.add_item(discord.ui.TextDisplay(f"-# Ticket ID: {self.channel_id} · Creator: <@{self.creator_id}>"))
        self.add_item(container)

    async def close_ticket_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        cog: Optional[Any] = self.bot.get_cog("Tickets") or self.bot.get_cog("ticket")
        if cog and isinstance(interaction.channel, discord.TextChannel):
            await cog.execute_ticket_close(interaction.channel, interaction.user)

    async def call_staff_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild or not self.bot.db_manager or not isinstance(interaction.channel, discord.TextChannel):
            return

        cfg = await self.bot.db_manager.get_ticket_config(interaction.guild.id)
        if not cfg:
            return

        await self.bot.db_manager.update_ticket_ai_state(interaction.channel.id, ai_active=False)
        staff_role = interaction.guild.get_role(cfg.get("staff_role_id", 0))
        ping = staff_role.mention if staff_role else "@here"
        await interaction.channel.send(f"{ping} **Staff Requested!**")
        await interaction.followup.send("Human staff notified.", ephemeral=True)


class ClosedTicketView(ModernV2LayoutView):
    """Persistent Components V2 view attached to closed ticket channels containing the Delete button."""

    def __init__(
        self,
        bot: commands.Bot,
        summary_title: str = "Ticket Summary",
        summary_text: str = "",
        user_id: int = 0,
        closed_by_mention: str = "",
        opened_ts: int = 0,
        channel_id: int = 0,
    ) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.summary_title = summary_title
        self.summary_text = summary_text
        self.user_id = user_id
        self.closed_by_mention = closed_by_mention
        self.opened_ts = opened_ts
        self.channel_id = channel_id
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay(f"## {self.summary_title}"))
        if self.summary_text:
            container.add_item(discord.ui.TextDisplay(self.summary_text))
            container.add_item(discord.ui.Separator(visible=True))

        details = []
        if self.user_id:
            details.append(f"**User**: <@{self.user_id}>")
        if self.closed_by_mention:
            details.append(f"**Closed By**: {self.closed_by_mention}")
        if self.opened_ts:
            details.append(f"**Opened At**: <t:{self.opened_ts}:f>")

        if details:
            container.add_item(discord.ui.TextDisplay("\n".join(details)))
            container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        del_btn = discord.ui.Button(
            label="Delete Ticket",
            style=discord.ButtonStyle.danger,
            custom_id="closed_ticket_delete_btn",
            emoji="🗑️",
        )
        del_btn.callback = self.delete_ticket_btn
        row.add_item(del_btn)
        container.add_item(row)
        container.add_item(discord.ui.TextDisplay(f"-# Ticket Channel ID: {self.channel_id} · Dexel Ticketing"))
        self.add_item(container)

    async def delete_ticket_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)

        if not interaction.guild or not self.bot.db_manager or not isinstance(interaction.channel, discord.TextChannel):
            return

        await self.bot.db_manager.delete_ticket_db(interaction.channel.id)
        await asyncio.sleep(5)
        try:
            await interaction.channel.delete(reason="Ticket deleted")
        except (discord.NotFound, discord.Forbidden):
            pass


class EmbedInfoModal(discord.ui.Modal, title="Ticket Welcome Embed Config"):
    embed_title = discord.ui.TextInput(
        label="Embed Title",
        placeholder="e.g. Support & Inquiries Ticket",
        default="Support Ticket",
        max_length=250,
        required=True,
    )
    embed_description = discord.ui.TextInput(
        label="Embed Description",
        style=discord.TextStyle.paragraph,
        placeholder="Welcome! Please describe your inquiry in detail.",
        default="Welcome! A staff member or AI assistant will assist you shortly.",
        max_length=1500,
        required=True,
    )

    def __init__(self, wizard: "TicketSetupWizard") -> None:
        super().__init__()
        self.wizard = wizard

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.wizard.data["embed_title"] = self.embed_title.value.strip()
        self.wizard.data["embed_description"] = self.embed_description.value.strip()
        await interaction.response.defer()
        await self.wizard.update_step(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in EmbedInfoModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while saving embed details. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while saving embed details. Please try again.", ephemeral=True)
        except Exception:
            pass


class TimeoutModal(discord.ui.Modal, title="Auto-Close Timeout Config"):
    timeout_str = discord.ui.TextInput(
        label="Inactivity Timeout (e.g. 5m, 15m, 1h)",
        placeholder="Enter duration (e.g. 5m, 30m, 1h - max 60m)",
        default="5m",
        max_length=20,
        required=True,
    )

    def __init__(self, wizard: "TicketSetupWizard") -> None:
        super().__init__()
        self.wizard = wizard

    async def on_submit(self, interaction: discord.Interaction) -> None:
        secs = parse_duration(self.timeout_str.value)
        if secs is None or secs <= 0 or secs > 3600:
            await interaction.response.send_message(
                "❌ Invalid duration! Please provide a duration like `5m`, `30m`, or `1h` (maximum 60m).",
                ephemeral=True,
            )
            return

        self.wizard.data["auto_close_seconds"] = secs
        await interaction.response.defer()
        await self.wizard.update_step(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in TimeoutModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while saving timeout settings. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while saving timeout settings. Please try again.", ephemeral=True)
        except Exception:
            pass


class AIPromptModal(discord.ui.Modal, title="AI Pre-Info System Prompt"):
    system_prompt = discord.ui.TextInput(
        label="AI System Prompt / Guidelines",
        style=discord.TextStyle.paragraph,
        placeholder="Provide background info and rules for the AI assistant...",
        default="You are an intelligent support assistant for our Discord community. Answer questions accurately and concisely.",
        max_length=2000,
        required=True,
    )

    def __init__(self, wizard: "TicketSetupWizard") -> None:
        super().__init__()
        self.wizard = wizard

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.wizard.data["ai_system_prompt"] = self.system_prompt.value.strip()
        await interaction.response.defer()
        await self.wizard.update_step(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in AIPromptModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while saving system prompt. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while saving system prompt. Please try again.", ephemeral=True)
        except Exception:
            pass


class TicketSetupWizard(ModernV2LayoutView):
    """Interactive Components V2 multi-step wizard for configuring the ticketing system."""

    def __init__(self, bot: commands.Bot, user: discord.User, guild: discord.Guild, existing_data: Optional[dict] = None) -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.user = user
        self.guild = guild
        self.step = 1
        self.data = existing_data or {
            "category_id": None,
            "staff_role_id": None,
            "embed_title": "Support Ticket",
            "embed_description": "Welcome! A staff member or AI assistant will assist you shortly.",
            "ai_enabled": True,
            "ai_system_prompt": "You are an intelligent support assistant for our Discord community. Answer questions accurately and concisely.",
            "auto_close_seconds": 300,
            "log_channel_id": None,
            "panel_channel_id": None,
        }
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        cat_str = f"<#{self.data['category_id']}>" if self.data["category_id"] else "*Not set*"
        role_str = f"<@&{self.data['staff_role_id']}>" if self.data["staff_role_id"] else "*Not set*"
        log_str = f"<#{self.data['log_channel_id']}>" if self.data["log_channel_id"] else "*Not set*"
        panel_str = f"<#{self.data['panel_channel_id']}>" if self.data["panel_channel_id"] else "*Not set*"
        mins = self.data['auto_close_seconds'] // 60

        container.add_item(discord.ui.TextDisplay("## Ticket System Setup Wizard"))

        step_descriptions = {
            1: "Step 1/7: Select the **Category Channel** where ticket channels will be created.",
            2: "Step 2/7: Select the **Staff Role** that has access to view/manage tickets.",
            3: "Step 3/7: Click below to customize the **Welcome Embed Title & Description**.",
            4: "Step 4/7: Toggle **AI Auto-Response** and configure mandatory pre-info prompt.",
            5: "Step 5/7: Set the **Auto-Close Timeout** for inactive tickets (max 60m).",
            6: "Step 6/7: Select the **Ticket Log Channel** for moderation records & summaries.",
            7: "Step 7/7: Select the **Channel** where the Ticket Creation Panel message (+ button) will be posted.",
            8: "All steps completed. Click **Save & Deploy Ticket Panel** below.",
        }
        container.add_item(discord.ui.TextDisplay(step_descriptions.get(self.step, "")))
        container.add_item(discord.ui.Separator(visible=True))

        summary_lines = [
            f"• **1. Category Channel**: {cat_str}",
            f"• **2. Staff Role**: {role_str}",
            f"• **3. Log Channel**: {log_str}",
            f"• **4. Panel Target**: {panel_str}",
            f"• **5. Welcome Title**: `{self.data['embed_title']}`",
            f"• **6. AI Auto-Response**: `{'Enabled' if self.data['ai_enabled'] else 'Disabled'}`",
            f"• **7. Auto-Close Timeout**: `{mins} minute(s)`",
        ]
        container.add_item(discord.ui.TextDisplay("\n".join(summary_lines)))
        container.add_item(discord.ui.Separator(visible=True))

        row1 = discord.ui.ActionRow()
        row2 = discord.ui.ActionRow()

        if self.step == 1:
            select = discord.ui.ChannelSelect(
                channel_types=[discord.ChannelType.category],
                placeholder="Step 1: Select Ticket Category Channel...",
                min_values=1,
                max_values=1,
            )
            select.callback = self.on_category_select
            row1.add_item(select)
        elif self.step == 2:
            select = discord.ui.RoleSelect(
                placeholder="Step 2: Select Staff Role (Access to Tickets)...",
                min_values=1,
                max_values=1,
            )
            select.callback = self.on_role_select
            row1.add_item(select)
        elif self.step == 3:
            btn = discord.ui.Button(label="Configure Welcome Info", style=discord.ButtonStyle.primary)
            btn.callback = self.on_embed_modal_click
            row1.add_item(btn)
        elif self.step == 4:
            toggle_label = "AI Enabled: YES" if self.data["ai_enabled"] else "AI Enabled: NO"
            toggle_style = discord.ButtonStyle.success if self.data["ai_enabled"] else discord.ButtonStyle.danger
            toggle_btn = discord.ui.Button(label=toggle_label, style=toggle_style)
            toggle_btn.callback = self.on_ai_toggle_click
            row1.add_item(toggle_btn)

            prompt_btn = discord.ui.Button(label="Edit AI Prompt", style=discord.ButtonStyle.secondary)
            prompt_btn.callback = self.on_ai_prompt_click
            row1.add_item(prompt_btn)

            next_btn = discord.ui.Button(label="Continue", style=discord.ButtonStyle.primary)
            next_btn.callback = self.on_next_click
            row1.add_item(next_btn)
        elif self.step == 5:
            btn = discord.ui.Button(label="Configure Timeout", style=discord.ButtonStyle.primary)
            btn.callback = self.on_timeout_modal_click
            row1.add_item(btn)
        elif self.step == 6:
            select = discord.ui.ChannelSelect(
                channel_types=[discord.ChannelType.text],
                placeholder="Step 6: Select Ticket Log Channel...",
                min_values=1,
                max_values=1,
            )
            select.callback = self.on_log_select
            row1.add_item(select)
        elif self.step == 7:
            select = discord.ui.ChannelSelect(
                channel_types=[discord.ChannelType.text],
                placeholder="Step 7: Select Panel Channel...",
                min_values=1,
                max_values=1,
            )
            select.callback = self.on_panel_channel_select
            row1.add_item(select)
        elif self.step == 8:
            save_btn = discord.ui.Button(label="Save & Deploy Ticket Panel", style=discord.ButtonStyle.success)
            save_btn.callback = self.on_save_click
            row1.add_item(save_btn)

        if self.step > 1:
            back_btn = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary)
            back_btn.callback = self.on_back_click
            # Steps with a full-width select menu (1, 2, 6, 7) must put buttons in row2
            if self.step in (2, 6, 7):
                row2.add_item(back_btn)
            else:
                row1.add_item(back_btn)

        container.add_item(row1)
        if len(row2.children) > 0:
            container.add_item(row2)
        container.add_item(discord.ui.TextDisplay(f"-# Step {min(self.step, 7)} of 7"))
        self.add_item(container)

    async def on_back_click(self, interaction: discord.Interaction) -> None:
        self.step = max(1, self.step - 1)
        self._build_layout()
        await interaction.response.edit_message(view=self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("You cannot interact with this wizard session.", ephemeral=True)
            return False
        return True

    async def update_step(self, interaction: discord.Interaction) -> None:
        self.step += 1
        self._build_layout()
        if interaction.response.is_done():
            await interaction.followup.edit_message(message_id=interaction.message.id if interaction.message else 0, view=self)
        else:
            await interaction.response.edit_message(view=self)

    async def on_category_select(self, interaction: discord.Interaction) -> None:
        select = interaction.data.get("values", []) # type: ignore
        if select:
            self.data["category_id"] = int(select[0])
        await interaction.response.defer()
        await self.update_step(interaction)

    async def on_role_select(self, interaction: discord.Interaction) -> None:
        select = interaction.data.get("values", []) # type: ignore
        if select:
            self.data["staff_role_id"] = int(select[0])
        await interaction.response.defer()
        await self.update_step(interaction)

    async def on_embed_modal_click(self, interaction: discord.Interaction) -> None:
        modal = EmbedInfoModal(self)
        await interaction.response.send_modal(modal)

    async def on_ai_toggle_click(self, interaction: discord.Interaction) -> None:
        self.data["ai_enabled"] = not self.data["ai_enabled"]
        self._build_layout()
        await interaction.response.edit_message(view=self)

    async def on_ai_prompt_click(self, interaction: discord.Interaction) -> None:
        modal = AIPromptModal(self)
        await interaction.response.send_modal(modal)

    async def on_next_click(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.update_step(interaction)

    async def on_timeout_modal_click(self, interaction: discord.Interaction) -> None:
        modal = TimeoutModal(self)
        await interaction.response.send_modal(modal)

    async def on_log_select(self, interaction: discord.Interaction) -> None:
        select = interaction.data.get("values", []) # type: ignore
        if select:
            self.data["log_channel_id"] = int(select[0])
        await interaction.response.defer()
        await self.update_step(interaction)

    async def on_panel_channel_select(self, interaction: discord.Interaction) -> None:
        select = interaction.data.get("values", []) # type: ignore
        if select:
            self.data["panel_channel_id"] = int(select[0])
        await interaction.response.defer()
        await self.update_step(interaction)

    async def on_save_click(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if not interaction.guild or not self.bot.db_manager:
            return

        await self.bot.db_manager.set_ticket_config(
            guild_id=interaction.guild.id,
            category_id=self.data["category_id"],
            staff_role_id=self.data["staff_role_id"],
            embed_title=self.data["embed_title"],
            embed_description=self.data["embed_description"],
            log_channel_id=self.data["log_channel_id"],
            ai_enabled=self.data["ai_enabled"],
            ai_system_prompt=self.data["ai_system_prompt"],
            auto_close_seconds=self.data["auto_close_seconds"],
        )

        # Deploy ticket panel message automatically to selected panel_channel_id
        target_ch = interaction.guild.get_channel(self.data["panel_channel_id"]) if self.data.get("panel_channel_id") else interaction.channel
        if isinstance(target_ch, discord.TextChannel):
            panel_view = TicketPanelView(
                self.bot,
                embed_title=self.data["embed_title"],
                embed_description=self.data["embed_description"],
            )
            panel_msg = await target_ch.send(view=panel_view)

            await self.bot.db_manager.update_ticket_panel(
                interaction.guild.id, target_ch.id, panel_msg.id
            )

        cfg_row = await self.bot.db_manager.get_ticket_config(interaction.guild.id)
        dash_view = TicketDashboardView(self.bot, interaction.user, interaction.guild, cfg_row or self.data)
        await interaction.edit_original_response(view=dash_view)


class AddFAQModal(discord.ui.Modal, title="Add Server FAQ (RAG Knowledge Base)"):
    faq_question = discord.ui.TextInput(
        label="FAQ Question / Topic",
        placeholder="e.g. How do I get verified in this server?",
        max_length=200,
        required=True,
    )
    faq_answer = discord.ui.TextInput(
        label="FAQ Answer / Instructions",
        placeholder="e.g. Go to #verify and click the green verify button...",
        style=discord.TextStyle.paragraph,
        max_length=1500,
        required=True,
    )

    def __init__(self, parent_view: "TicketFAQDashboardView") -> None:
        super().__init__()
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if not interaction.guild or not self.parent_view.bot.db_manager:
            return

        q_text = self.faq_question.value.strip()
        a_text = self.faq_answer.value.strip()

        llm = LLMHelper()
        emb = await llm.get_embedding(f"{q_text}\n{a_text}")

        success, msg = await self.parent_view.bot.db_manager.add_ticket_faq(
            guild_id=interaction.guild.id,
            question=q_text,
            answer=a_text,
            embedding=emb,
        )

        if not success:
            await interaction.followup.send(f"⚠️ {msg}", ephemeral=True)
            return

        await self.parent_view.refresh_and_update(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in AddFAQModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while adding this FAQ entry. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while adding this FAQ entry. Please try again.", ephemeral=True)
        except Exception:
            pass


class RemoveFAQSelect(discord.ui.Select):
    def __init__(self, faqs: List[Any], parent_view: "TicketFAQDashboardView") -> None:
        self.parent_view = parent_view
        options = [
            discord.SelectOption(
                label=f"FAQ #{f['id']}: {f['question'][:80]}",
                value=str(f["id"]),
                description=f"{f['answer'][:90]}...",
                emoji="🗑️",
            )
            for f in faqs[:25]
        ]
        super().__init__(
            placeholder="Select an FAQ to delete...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if not interaction.guild or not self.parent_view.bot.db_manager:
            return
        faq_id = int(self.values[0])
        await self.parent_view.bot.db_manager.delete_ticket_faq(interaction.guild.id, faq_id)
        await self.parent_view.refresh_and_update(interaction)


class TicketRulesModal(discord.ui.Modal, title="📜 Server Rules Configuration"):
    rules_input = discord.ui.TextInput(
        label="Official Server Rules",
        placeholder="1. Be respectful\n2. No spam\n3. Keep channels on-topic...",
        style=discord.TextStyle.paragraph,
        max_length=2000,
        required=False,
    )

    def __init__(self, parent_view: Any, current_rules: str = "") -> None:
        super().__init__()
        self.parent_view = parent_view
        if current_rules:
            self.rules_input.default = current_rules

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild or not self.parent_view.bot.db_manager:
            return

        rules_text = self.rules_input.value.strip()
        await self.parent_view.bot.db_manager.set_server_rules(
            interaction.guild.id, rules_text, interaction.user.id
        )

        if hasattr(self.parent_view, "refresh_and_update"):
            await self.parent_view.refresh_and_update(interaction)
        else:
            await interaction.followup.send("✅ Server rules updated successfully (shared across Tickets and AI).", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in TicketRulesModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while saving server rules. Please try again.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while saving server rules. Please try again.", ephemeral=True)
        except Exception:
            pass


class TicketFAQDashboardView(ModernV2LayoutView):
    """Components V2 view for managing server ticket FAQs & Rules (Knowledge Base)."""

    def __init__(self, bot: commands.Bot, user: discord.User, guild: discord.Guild) -> None:
        super().__init__(timeout=900.0)
        self.bot = bot
        self.user = user
        self.guild = guild
        self.faqs: List[Any] = []
        self.rules_text: str = ""

    async def initialize(self) -> None:
        if self.bot.db_manager:
            self.faqs = await self.bot.db_manager.get_ticket_faqs(self.guild.id)
            self.rules_text = await self.bot.db_manager.get_server_rules(self.guild.id)
        else:
            self.faqs = []
            self.rules_text = ""
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        rules_status = f"`{len(self.rules_text)} chars configured`" if self.rules_text else "*Not configured yet*"

        container.add_item(discord.ui.TextDisplay(f"## Server Knowledge Base & FAQs — {self.guild.name}"))
        container.add_item(
            discord.ui.TextDisplay(
                f"• **Server Rules**: {rules_status}\n"
                f"• **FAQs**: **{len(self.faqs)}/10** configured\n\n"
                "The Ticket AI Agent uses **Semantic Vector Search (RAG)** over FAQs and server rules to answer user inquiries accurately."
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        if not self.faqs:
            container.add_item(discord.ui.TextDisplay("*No custom FAQs added yet. Click **Add FAQ** below to add one.*"))
        else:
            faq_lines = []
            for idx, f in enumerate(self.faqs, 1):
                ans_preview = f["answer"]
                if len(ans_preview) > 100:
                    ans_preview = ans_preview[:100] + "..."
                faq_lines.append(f"**{idx}. {f['question']}**\n{ans_preview}")
            container.add_item(discord.ui.TextDisplay("\n\n".join(faq_lines)))

        container.add_item(discord.ui.Separator(visible=True))

        row1 = discord.ui.ActionRow()
        if len(self.faqs) < 10:
            add_btn = discord.ui.Button(label="Add FAQ", style=discord.ButtonStyle.success)
            add_btn.callback = self.on_add_faq_click
            row1.add_item(add_btn)

        rules_btn = discord.ui.Button(label="Server Rules", style=discord.ButtonStyle.primary)
        rules_btn.callback = self.on_rules_click
        row1.add_item(rules_btn)

        back_btn = discord.ui.Button(label="Back to Dashboard", style=discord.ButtonStyle.secondary)
        back_btn.callback = self.on_back_click
        row1.add_item(back_btn)

        container.add_item(row1)

        if self.faqs:
            row_sel = discord.ui.ActionRow()
            row_sel.add_item(RemoveFAQSelect(self.faqs, self))
            container.add_item(row_sel)

        container.add_item(discord.ui.TextDisplay("-# Shared with AI Channel • Cosine Similarity RAG"))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("❌ Only the command invoker can control this menu.", ephemeral=True)
            return False
        return True

    async def on_add_faq_click(self, interaction: discord.Interaction) -> None:
        modal = AddFAQModal(self)
        await interaction.response.send_modal(modal)

    async def on_rules_click(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        rules_view = RulesManagementView(
            bot=self.bot,
            guild=interaction.guild,
            user_id=self.user.id,
            current_rules=self.rules_text,
            parent_view=self,
        )
        await interaction.response.edit_message(view=rules_view)

    async def on_back_click(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if not interaction.guild or not self.bot.db_manager:
            return
        cfg_row = await self.bot.db_manager.get_ticket_config(interaction.guild.id)
        if not cfg_row:
            return
        dash_view = TicketDashboardView(self.bot, self.user, self.guild, cfg_row)
        await interaction.edit_original_response(view=dash_view)

    async def refresh_and_update(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await self.initialize()
        await interaction.edit_original_response(view=self)


class TicketDashboardView(ModernV2LayoutView):
    """Components V2 Configuration Dashboard View shown when /ticket config is executed on an existing config."""

    def __init__(self, bot: commands.Bot, user: discord.User, guild: discord.Guild, cfg: Union[Any, dict]) -> None:
        super().__init__(timeout=900.0)
        self.bot = bot
        self.user = user
        self.guild = guild
        self.cfg = cfg
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        cat = self.guild.get_channel(self.cfg["category_id"])
        cat_str = cat.mention if cat else f"`ID: {self.cfg['category_id']}`"

        role = self.guild.get_role(self.cfg["staff_role_id"])
        role_str = role.mention if role else f"`ID: {self.cfg['staff_role_id']}`"

        log_ch = self.guild.get_channel(self.cfg["log_channel_id"])
        log_str = log_ch.mention if log_ch else f"`ID: {self.cfg['log_channel_id']}`"

        mins = self.cfg["auto_close_seconds"] // 60
        panel_info = f"Sent in <#{self.cfg['panel_channel_id']}>" if self.cfg.get("panel_channel_id") else "Not deployed"

        container.add_item(discord.ui.TextDisplay(f"## Ticket System Configuration — {self.guild.name}"))
        container.add_item(discord.ui.TextDisplay("Below is the active ticket configuration for this server."))
        container.add_item(discord.ui.Separator(visible=True))

        info_lines = [
            f"• **Category**: {cat_str}",
            f"• **Staff Role**: {role_str}",
            f"• **Log Channel**: {log_str}",
            f"• **ReAct AI Responses**: `{'Enabled' if self.cfg['ai_enabled'] else 'Disabled'}`",
            f"• **Auto-Close Time**: `{mins} minute(s)`",
            f"• **Panel Status**: {panel_info}",
            f"• **Embed Title**: `{self.cfg['embed_title']}`",
            f"• **Embed Description**: {self.cfg['embed_description']}",
        ]
        container.add_item(discord.ui.TextDisplay("\n".join(info_lines)))
        container.add_item(discord.ui.Separator(visible=True))

        row1 = discord.ui.ActionRow()
        send_pnl = discord.ui.Button(label="Send Panel", style=discord.ButtonStyle.success)
        send_pnl.callback = self.send_panel_btn
        row1.add_item(send_pnl)

        faq_btn = discord.ui.Button(label="Knowledge & FAQs", style=discord.ButtonStyle.primary)
        faq_btn.callback = self.manage_faqs_btn
        row1.add_item(faq_btn)

        rules_btn = discord.ui.Button(label="Server Rules", style=discord.ButtonStyle.secondary)
        rules_btn.callback = self.server_rules_btn
        row1.add_item(rules_btn)

        row2 = discord.ui.ActionRow()
        restart_btn = discord.ui.Button(label="Restart Setup", style=discord.ButtonStyle.secondary)
        restart_btn.callback = self.restart_setup_btn
        row2.add_item(restart_btn)

        del_btn = discord.ui.Button(label="Delete Config", style=discord.ButtonStyle.danger)
        del_btn.callback = self.delete_config_btn
        row2.add_item(del_btn)

        container.add_item(row1)
        container.add_item(row2)
        container.add_item(discord.ui.TextDisplay("-# Click 'Send Panel' above to post the ticket creation message."))

        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("Only the command invoker can control this dashboard.", ephemeral=True)
            return False
        return True

    async def send_panel_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not interaction.guild or not self.bot.db_manager:
            return

        cfg = await self.bot.db_manager.get_ticket_config(interaction.guild.id)
        if not cfg:
            await interaction.followup.send("Ticket configuration missing.", ephemeral=True)
            return

        panel_view = TicketPanelView(
            self.bot,
            embed_title=cfg['embed_title'],
            embed_description=cfg['embed_description'],
            embed_color=cfg["embed_color"] or COLOR_DEFAULT,
        )
        panel_msg = await interaction.channel.send(view=panel_view) # type: ignore

        await self.bot.db_manager.update_ticket_panel(
            interaction.guild.id, interaction.channel_id, panel_msg.id
        )
        await interaction.followup.send(f"Ticket creation panel successfully posted in {interaction.channel.mention}!", ephemeral=True)

    async def manage_faqs_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if not interaction.guild:
            return
        faq_view = TicketFAQDashboardView(self.bot, interaction.user, interaction.guild)
        await faq_view.initialize()
        await interaction.edit_original_response(view=faq_view)

    async def server_rules_btn(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        current_rules = ""
        if self.bot.db_manager:
            current_rules = await self.bot.db_manager.get_server_rules(interaction.guild.id)
        rules_view = RulesManagementView(
            bot=self.bot,
            guild=interaction.guild,
            user_id=self.user.id,
            current_rules=current_rules,
            parent_view=self,
        )
        await interaction.response.edit_message(view=rules_view)

    async def restart_setup_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        wizard = TicketSetupWizard(self.bot, interaction.user, interaction.guild)
        await interaction.edit_original_response(view=wizard)

    async def delete_config_btn(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if interaction.guild and self.bot.db_manager:
            await self.bot.db_manager.delete_ticket_config(interaction.guild.id)

        deleted_view = create_v2_card_view(
            title="Ticket Configuration Deleted",
            description="The ticketing system configuration for this server has been removed.",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.edit_original_response(view=deleted_view)


@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
@app_commands.allowed_installs(guilds=True, users=False)
class Tickets(commands.GroupCog, name="ticket", description="Ticket system commands"):
    """Multi-purpose Ticketing System Cog powered by autonomous ReAct Agentic AI."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.llm = LLMHelper()
        self.agent = AgentRunner()
        self.ticket_histories: Dict[int, deque[types.Content]] = defaultdict(lambda: deque(maxlen=20))
        self.inactivity_warned: set[int] = set()
        self.auto_close_loop.start()

    def cog_unload(self) -> None:
        self.auto_close_loop.cancel()

    async def get_or_build_history(self, channel: discord.TextChannel) -> List[types.Content]:
        """Retrieves active conversation history or reconstructs turns from recent messages."""
        if channel.id in self.ticket_histories and len(self.ticket_histories[channel.id]) > 0:
            return list(self.ticket_histories[channel.id])

        recent_messages: List[discord.Message] = []
        async for m in channel.history(limit=15, oldest_first=True):
            if m.type in VALID_MSG_TYPES:
                recent_messages.append(m)

        history = reconstruct_ticket_history(recent_messages, self.bot.user.id if self.bot.user else 0)
        self.ticket_histories[channel.id] = deque(history, maxlen=20)
        return history

    @app_commands.command(name="config", description="Configure or view the server ticket system settings")
    @command_cooldown(1, 3.0)
    @app_commands.checks.has_permissions(manage_guild=True)
    @require_bot_in_guild()
    async def ticket_config(self, interaction: discord.Interaction) -> None:
        """Main configuration command for administrators."""
        await interaction.response.defer()

        if not interaction.guild or not self.bot.db_manager:
            await interaction.followup.send("❌ Server or database context unavailable.")
            return

        cfg = await self.bot.db_manager.get_ticket_config(interaction.guild.id)
        if not cfg:
            wizard = TicketSetupWizard(self.bot, interaction.user, interaction.guild)
            await interaction.followup.send(view=wizard)
        else:
            dash_view = TicketDashboardView(self.bot, interaction.user, interaction.guild, cfg)
            await interaction.followup.send(view=dash_view)

    @app_commands.command(name="close", description="Close the current ticket channel")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def ticket_close(self, interaction: discord.Interaction) -> None:
        """Close command executable inside a ticket channel."""
        await interaction.response.defer()
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.followup.send("❌ Command can only be executed in a text channel.")
            return

        await self.execute_ticket_close(interaction.channel, interaction.user)

    async def execute_ticket_close(self, channel: discord.TextChannel, closed_by: Union[discord.User, discord.Member]) -> None:
        """Core ticket closing workflow with summary generation."""
        if not self.bot.db_manager or not channel.guild:
            return

        ticket = await self.bot.db_manager.get_ticket_by_channel(channel.id)
        if not ticket or ticket["status"] == "closed":
            try:
                await channel.send("❌ This channel is not an active ticket.")
            except discord.HTTPException:
                pass
            return

        cfg = await self.bot.db_manager.get_ticket_config(channel.guild.id)

        # Update DB status & clean up in-memory history
        await self.bot.db_manager.close_ticket_db(channel.id, closed_by.id)
        self.ticket_histories.pop(channel.id, None)

        # Update channel permissions to lock messaging
        try:
            creator_member = channel.guild.get_member(ticket["user_id"])
            if creator_member:
                await channel.set_permissions(creator_member, send_messages=False, read_messages=True)

            if cfg and cfg["staff_role_id"]:
                staff_role = channel.guild.get_role(cfg["staff_role_id"])
                if staff_role:
                    await channel.set_permissions(staff_role, send_messages=False, read_messages=True)

            await channel.set_permissions(channel.guild.default_role, send_messages=False, read_messages=False)
            await channel.edit(name=f"closed-{channel.name[:90]}")
        except discord.HTTPException as e:
            logger.warning(f"Failed updating permissions/name for closed ticket {channel.id}: {e}")

        await channel.send("🔒 **Ticket Closed.** Generating summary transcript...")

        # Fetch up to 500 history messages for summary
        raw_messages: List[discord.Message] = []
        async for msg in channel.history(limit=500, oldest_first=True):
            raw_messages.append(msg)

        formatted_text = format_messages(raw_messages)
        if not formatted_text.strip():
            summary_text = "No user messages recorded in this ticket."
        else:
            if len(formatted_text) > ROUGH_TOKEN_LIMIT:
                formatted_text = formatted_text[-ROUGH_TOKEN_LIMIT:]

            server_ctx = await build_server_info_prompt(self.bot.db_manager, channel.guild)
            prompt = (
                "You are an expert conversation summarizer for Discord support tickets.\n"
                f"{server_ctx}\n\n"
                "Review the following Discord support ticket transcript and generate an accurate, concise executive summary.\n"
                "You MUST identify what the user originally opened the ticket for (from the opening reason embed or initial messages), "
                "what assistance or answers were given by the AI assistant or staff, and how it concluded.\n\n"
                "Format your summary strictly using these three bold headers:\n"
                "**Key Issue/Question:** <What the user was asking about or experiencing>\n\n"
                "**Actions Taken:** <What assistance, explanation, or answers were provided>\n\n"
                "**Final Outcome:** <How the ticket was concluded or resolved>\n\n"
                f"Transcript:\n{formatted_text}\n\nSummary:"
            )
            summary_res, _ = await self.llm.askllm(prompt, include_safety_prompt=False)
            summary_text = summary_res if isinstance(summary_res, str) else "Summary generation unavailable."

        created_ts = int(ticket["created_at"].timestamp()) if ticket.get("created_at") else int(datetime.now(timezone.utc).timestamp())
        summary_view = create_v2_card_view(
            title=f"Ticket Summary — #{channel.name}",
            description=summary_text,
            fields=[
                ("User", f"<@{ticket['user_id']}>", True),
                ("Closed By", closed_by.mention, True),
                ("Opened At", f"<t:{created_ts}:f>", True),
            ],
            footer=f"Ticket Channel ID: {channel.id} · Dexel Ticketing",
            accent_color=COLOR_DEFAULT,
        )

        # Delivery 1: Ticket Creator DM
        try:
            creator = self.bot.get_user(ticket["user_id"]) or await self.bot.fetch_user(ticket["user_id"])
            if creator:
                await creator.send(
                    content=f"Your ticket in **{channel.guild.name}** has been closed. Here is your summary:",
                    view=summary_view,
                )
        except (discord.Forbidden, discord.HTTPException):
            logger.info(f"Could not send DM summary to ticket creator {ticket['user_id']}")

        # Delivery 2: Log Channel
        if cfg and cfg.get("log_channel_id"):
            log_ch = channel.guild.get_channel(cfg["log_channel_id"])
            if log_ch is None:
                try:
                    log_ch = await channel.guild.fetch_channel(cfg["log_channel_id"])
                except (discord.NotFound, discord.Forbidden):
                    await self.bot.db_manager.update_ticket_config(channel.guild.id, log_channel_id=None)
                    log_ch = None
                except discord.HTTPException:
                    pass
            if isinstance(log_ch, discord.TextChannel):
                try:
                    await log_ch.send(view=summary_view)
                except (discord.NotFound, discord.Forbidden):
                    await self.bot.db_manager.update_ticket_config(channel.guild.id, log_channel_id=None)
                except discord.HTTPException as e:
                    logger.warning(f"Failed posting summary to log channel {cfg['log_channel_id']}: {e}")

        # Delivery 3: Ticket Channel itself + Delete Button
        closed_view = ClosedTicketView(
            self.bot,
            summary_title=f"Ticket Summary — #{channel.name}",
            summary_text=summary_text,
            user_id=ticket["user_id"],
            closed_by_mention=closed_by.mention,
            opened_ts=created_ts,
            channel_id=channel.id,
        )
        await channel.send(view=closed_view)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Listener for ticket messages and autonomous ReAct AI agent responses."""
        if message.author.bot or not message.guild or not isinstance(message.channel, discord.TextChannel):
            return

        if not self.bot.db_manager:
            return

        ticket = await self.bot.db_manager.get_ticket_by_channel(message.channel.id)
        if not ticket or ticket["status"] != "open":
            return

        cfg = await self.bot.db_manager.get_ticket_config(message.guild.id)
        if not cfg:
            return

        bot_member = message.guild.me or message.guild.get_member(self.bot.user.id)
        if bot_member:
            perms = message.channel.permissions_for(bot_member)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                return

        # Staff intervention check (only if message author is NOT the ticket creator)
        is_staff = False
        if message.author.id != ticket["user_id"] and isinstance(message.author, discord.Member):
            if message.author.guild_permissions.administrator:
                is_staff = True
            elif cfg["staff_role_id"] and any(r.id == cfg["staff_role_id"] for r in message.author.roles):
                is_staff = True

        if is_staff:
            if ticket["ai_active"]:
                await self.bot.db_manager.update_ticket_ai_state(
                    message.channel.id, ai_active=False, last_message_by="staff"
                )
                notice_view = create_v2_card_view(
                    description="*AI assistant deactivated because staff responded.*",
                    accent_color=COLOR_DEFAULT,
                )
                await message.channel.send(view=notice_view)
            return

        # Handle user message for native ReAct AI agent
        if message.author.id == ticket["user_id"] and ticket["ai_active"] and cfg["ai_enabled"]:
            images_parts: List[Tuple[bytes, str]] = []
            if message.attachments:
                for att in message.attachments:
                    if att.content_type and att.content_type.startswith("image/"):
                        try:
                            images_parts.append(await self.llm._attachment_to_part(att))
                        except Exception:
                            pass

            server_ctx = await build_server_info_prompt(self.bot.db_manager, message.guild)
            sys_prompt = build_ticket_system_prompt(
                guild=message.guild,
                user=message.author,
                server_info=server_ctx,
                custom_prompt=cfg.get("ai_system_prompt", ""),
            )

            ctx = ToolContext(
                bot=self.bot,
                guild=message.guild,
                channel=message.channel,
                author=message.author,
                message=message,
                db=self.bot.db_manager,
            )

            # Get conversation history (prior to current message)
            history = await self.get_or_build_history(message.channel)

            # Reset inactivity warning on active user message
            self.inactivity_warned.discard(message.channel.id)

            async with message.channel.typing():
                try:
                    response_text, tokens, updated_history = await self.agent.run(
                        ctx=ctx,
                        user_prompt=message.content,
                        system_instruction=sys_prompt,
                        chat_history=history,
                        images=images_parts if images_parts else None,
                        allowed_categories=["support"],
                    )
                except Exception as e:
                    logger.error(f"Error in Ticket ReAct AI agent runner: {e}", exc_info=True)
                    await message.channel.send(
                        "*(AI assistant encountered an error. A staff member will assist you shortly.)*"
                    )
                    return

            # Update ticket history
            self.ticket_histories[message.channel.id] = deque(updated_history, maxlen=20)

            # Check if staff was requested via keywords as safety fallback
            user_text = message.content.lower()
            staff_user_keywords = [
                "call staff", "call the staff", "call a staff", "need staff", "get staff",
                "notify staff", "human staff", "speak to staff", "talk to staff", "contact staff",
                "request staff", "call human", "get a human", "real person", "talk to a person",
                "call admin", "get admin", "ping staff", "ping admin"
            ]
            if not ctx.extra.get("staff_called") and any(k in user_text for k in staff_user_keywords):
                from utils.agent.tools.ticket_tools import call_staff as call_staff_tool
                await call_staff_tool(ctx, reason="User requested staff assistance.")

            # Send agent text response
            if response_text:
                for chunk in split_discord_message(response_text):
                    await message.channel.send(chunk)

            # If staff was called or ticket closed, state is already handled
            if not ctx.extra.get("staff_called") and not ctx.extra.get("ticket_closed"):
                await self.bot.db_manager.update_ticket_ai_state(
                    message.channel.id, ai_active=True, last_message_by="ai", update_ai_time=True
                )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """Clean up DB ticket state and history cache if channel is deleted manually."""
        self.ticket_histories.pop(channel.id, None)
        if self.bot.db_manager:
            await self.bot.db_manager.delete_ticket_db(channel.id)

    @tasks.loop(minutes=hyperparams.TICKET_AUTO_CLOSE_LOOP_MINUTES)
    async def auto_close_loop(self) -> None:
        """Background task checking every 1 min for inactive AI tickets."""
        if not self.bot.db_manager:
            return

        try:
            inactive_tickets = await self.bot.db_manager.get_inactive_ai_tickets()
            for rec in inactive_tickets:
                channel = self.bot.get_channel(rec["channel_id"])
                if not isinstance(channel, discord.TextChannel):
                    self.ticket_histories.pop(rec["channel_id"], None)
                    self.inactivity_warned.discard(rec["channel_id"])
                    await self.bot.db_manager.delete_ticket_db(rec["channel_id"])
                    continue

                elapsed = rec.get("elapsed_seconds") or 0
                timeout = rec["auto_close_seconds"]

                if elapsed >= timeout:
                    # 100% reached -> Close ticket
                    mins = timeout // 60
                    self.inactivity_warned.discard(channel.id)
                    await channel.send(
                        embed=discord.Embed(
                            description=f"*Ticket automatically closing due to {mins}+ minute(s) of inactivity following AI response.*",
                            color=COLOR_DEFAULT,
                        )
                    )
                    await self.execute_ticket_close(channel, self.bot.user)
                elif elapsed >= 0.7 * timeout and channel.id not in self.inactivity_warned:
                    # 70% reached -> Send graceful inactivity warning
                    rem_secs = max(0, timeout - elapsed)
                    rem_mins = max(1, int(rem_secs // 60))
                    warn_view = create_v2_card_view(
                        title="Inactivity Notice",
                        description=f"Are you still experiencing issues? This ticket has been inactive following the AI response and will **automatically close in ~{rem_mins} minute(s)** if no further reply is received.",
                        accent_color=COLOR_DEFAULT,
                    )
                    await channel.send(view=warn_view)
                    self.inactivity_warned.add(channel.id)
        except Exception as e:
            logger.error(f"Error in ticket auto-close loop: {e}")

    @auto_close_loop.before_loop
    async def before_auto_close(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    cog = Tickets(bot)
    await bot.add_cog(cog)

    # Register persistent views for bot restarts
    bot.add_view(TicketPanelView(bot))
    bot.add_view(TicketControlView(bot))
    bot.add_view(ClosedTicketView(bot))
