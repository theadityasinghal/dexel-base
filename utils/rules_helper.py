from __future__ import annotations

import re
from typing import Any, Callable, Coroutine, Dict, List, Optional, Tuple

import discord
from utils.ui import COLOR_DEFAULT, ModernV2LayoutView, create_v2_card_view, EMOJI_REPLY, EMOJI_REPLYCONT


async def summarize_rules_to_bullet_points(
    raw_rules: str,
    llm: Optional[Any] = None,
) -> str:
    """
    Distills raw extracted rules/messages into clean, concise, organized bullet-point rules
    using Gemini AI (with a fallback heuristic parser).
    """
    if not raw_rules or not raw_rules.strip():
        return ""

    # 1. Attempt AI distillation via LLM
    try:
        if llm is None:
            from utils.llm import LLMHelper
            llm = LLMHelper()

        prompt = (
            "You are an expert Discord server moderator assistant.\n"
            "Your task is to take the extracted raw text and embed information from a Discord server's rules channel "
            "and distill it into an organized, concise, clear list of summarized bullet point rules.\n\n"
            "Guidelines:\n"
            "- Extract and consolidate all actual rules, guidelines, policies, and behavior instructions.\n"
            "- Filter out unnecessary chatter, bot command spam, decorative fluff, duplicate greetings, or outdated announcements.\n"
            "- Format each rule as a clean, concise bullet point (e.g., '• **Rule Topic**: Brief clear explanation').\n"
            "- Keep each point brief, actionable, and easy to read.\n"
            "- Output ONLY the clean organized rules list. Do NOT include markdown code blocks around the entire output or introductory conversational text.\n\n"
            f"Raw rules channel content:\n{raw_rules[:8000]}"
        )

        res_text, _ = await llm._ask(prompt, max_output_tokens=1500)
        res_text = res_text.strip()
        # Clean any accidental outer markdown fences
        if res_text.startswith("```"):
            lines = res_text.splitlines()
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            res_text = "\n".join(lines).strip()

        if res_text:
            return res_text
    except Exception:
        # Fallback to local heuristic parser if LLM call fails
        pass

    # 2. Fallback heuristic summarizer
    lines = raw_rules.splitlines()
    bullets: List[str] = []
    for line in lines:
        cleaned = line.strip()
        if not cleaned:
            continue
        # Check if line looks like a rule (e.g. starts with number, bullet, bold, header)
        if re.match(r"^(\d+[\.\)]|[-•*]|#{1,4}|\*\*[^*]+\*\*|rule\s*\d+)", cleaned, re.IGNORECASE):
            # Normalize bullet
            sub_line = re.sub(r"^(\d+[\.\)]|[-•*]|#{1,4})\s*", "", cleaned).strip()
            if sub_line:
                bullets.append(f"• {sub_line}")
        elif len(cleaned) > 10 and not cleaned.startswith("http"):
            bullets.append(f"• {cleaned}")

    if bullets:
        return "\n".join(bullets)
    return raw_rules


async def fetch_and_parse_channel_rules(
    channel: discord.abc.GuildChannel,
    limit: int = 20,
    llm: Optional[Any] = None,
) -> Tuple[str, Dict[str, Any]]:
    """
    Fetches the last `limit` messages from a channel, extracts text from normal message
    bodies and all embed components (titles, descriptions, fields, footers), and
    compiles and distills them into organized, concise bullet point rules.

    Returns:
        tuple of (parsed_rules_text, stats_dict)
    """
    if not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel, discord.StageChannel)):
        raise ValueError("Selected channel is not a readable text channel or thread.")

    guild = channel.guild
    me = guild.me
    if me:
        perms = channel.permissions_for(me)
        if not perms.view_channel or not perms.read_messages or not perms.read_message_history:
            raise PermissionError(
                f"Missing permissions to read channel history in {channel.mention}. "
                "Please ensure the bot has `View Channel` and `Read Message History` permissions."
            )

    # Fetch last `limit` messages (history returns newest first by default)
    messages: List[discord.Message] = []
    try:
        async for msg in channel.history(limit=limit, oldest_first=False):
            messages.append(msg)
    except discord.Forbidden:
        raise PermissionError(f"Access forbidden when reading message history from {channel.mention}.")
    except Exception as e:
        raise RuntimeError(f"Failed to fetch message history from {channel.mention}: {e}")

    # Reverse so rules are ordered chronologically (oldest -> newest)
    messages.reverse()

    extracted_blocks: List[str] = []
    total_embeds = 0
    total_fields = 0

    for msg in messages:
        msg_parts: List[str] = []

        # 1. Plain text content
        if msg.content and msg.content.strip():
            msg_parts.append(msg.content.strip())

        # 2. Embed content
        if msg.embeds:
            for embed in msg.embeds:
                total_embeds += 1
                embed_parts: List[str] = []

                if embed.author and embed.author.name:
                    embed_parts.append(f"**{embed.author.name.strip()}**")

                if embed.title and embed.title.strip():
                    embed_parts.append(f"### {embed.title.strip()}")

                if embed.description and embed.description.strip():
                    embed_parts.append(embed.description.strip())

                if embed.fields:
                    for field in embed.fields:
                        total_fields += 1
                        f_name = field.name.strip() if field.name else ""
                        f_val = field.value.strip() if field.value else ""
                        if f_name and f_val:
                            embed_parts.append(f"**{f_name}**\n{f_val}")
                        elif f_val:
                            embed_parts.append(f_val)
                        elif f_name:
                            embed_parts.append(f"**{f_name}**")

                if embed.footer and embed.footer.text and embed.footer.text.strip():
                    embed_parts.append(f"_{embed.footer.text.strip()}_")

                if embed_parts:
                    msg_parts.append("\n".join(embed_parts))

        if msg_parts:
            combined_msg = "\n".join(msg_parts).strip()
            if combined_msg:
                extracted_blocks.append(combined_msg)

    raw_rules = "\n\n".join(extracted_blocks).strip()
    # Normalize excessive blank lines
    raw_rules = re.sub(r"\n{3,}", "\n\n", raw_rules).strip()

    # Distill into organized, short, summarized bullet point rules
    summarized_rules = await summarize_rules_to_bullet_points(raw_rules, llm=llm)
    final_rules = summarized_rules if summarized_rules.strip() else raw_rules

    stats = {
        "messages_scanned": len(messages),
        "messages_with_content": len(extracted_blocks),
        "embeds_parsed": total_embeds,
        "fields_parsed": total_fields,
        "raw_char_count": len(raw_rules),
        "char_count": len(final_rules),
    }

    return final_rules, stats


class GenericRulesModal(discord.ui.Modal, title="📜 Official Server Rules"):
    """Modal for administrators to manually edit or enter server rules."""

    rules_input = discord.ui.TextInput(
        label="Server Rules",
        style=discord.TextStyle.paragraph,
        placeholder="1. Be respectful to all members\n2. No spam or self-promotion\n3. Follow Discord ToS...",
        max_length=4000,
        required=False,
    )

    def __init__(
        self,
        current_rules: str = "",
        on_save_callback: Optional[Callable[[discord.Interaction, str], Coroutine[Any, Any, None]]] = None,
    ):
        super().__init__()
        self.on_save_callback = on_save_callback
        if current_rules:
            # TextInput max length is 4000 chars
            self.rules_input.default = current_rules[:4000]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        new_rules = self.rules_input.value.strip()
        if self.on_save_callback:
            await self.on_save_callback(interaction, new_rules)
        else:
            await interaction.response.send_message("✅ Server rules updated.", ephemeral=True)


class RulesChannelSelect(discord.ui.ChannelSelect):
    """Channel dropdown selector for importing rules from a channel."""

    def __init__(self, parent_view: "RulesManagementView"):
        super().__init__(
            placeholder="Select a channel to fetch rules from (e.g. #rules)...",
            channel_types=[
                discord.ChannelType.text,
                discord.ChannelType.news,
                discord.ChannelType.public_thread,
            ],
            min_values=1,
            max_values=1,
            row=0,
        )
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        selected_channel = self.values[0]

        if not isinstance(selected_channel, discord.abc.GuildChannel):
            if interaction.guild:
                ch = interaction.guild.get_channel(selected_channel.id)
                if ch:
                    selected_channel = ch

        try:
            parsed_rules, stats = await fetch_and_parse_channel_rules(
                selected_channel, limit=20  # type: ignore
            )
        except Exception as e:
            await interaction.followup.send(
                f"❌ Failed to fetch rules from {getattr(selected_channel, 'mention', 'the selected channel')}: {e}",
                ephemeral=True,
            )
            return

        if not parsed_rules:
            await interaction.followup.send(
                f"⚠️ No readable text or embed rules were found in the last 20 messages of {getattr(selected_channel, 'mention', 'that channel')}.",
                ephemeral=True,
            )
            return

        # Save to database
        db = self.parent_view.db
        if db and interaction.guild_id:
            await db.set_server_rules(interaction.guild_id, parsed_rules, interaction.user.id)

        self.parent_view.current_rules = parsed_rules

        # Build nice confirmation preview
        preview = parsed_rules[:600] + ("..." if len(parsed_rules) > 600 else "")
        embed = discord.Embed(
            title="Server Rules Imported & Summarized",
            description=(
                f"Successfully parsed and distilled rules from {getattr(selected_channel, 'mention', 'channel')} into organized bullet points!\n\n"
                f"• **Messages Scanned**: `{stats['messages_scanned']}` (Last 20 messages, chronological)\n"
                f"• **Embeds Processed**: `{stats['embeds_parsed']}` ({stats['fields_parsed']} fields)\n"
                f"• **Organized Rules Length**: `{stats['char_count']:,} characters`\n\n"
                f"**Summarized Rules Preview:**\n```md\n{preview}\n```\n"
                "*(These organized rules are automatically synced across Support Tickets RAG, AI Assistant, and `/server`)*"
            ),
            color=COLOR_DEFAULT,
        )

        await interaction.followup.send(embed=embed, ephemeral=True)

        if self.parent_view.on_update_callback:
            try:
                await self.parent_view.on_update_callback(interaction, parsed_rules)
            except Exception:
                pass
        else:
            await self.parent_view.refresh_view(interaction)


class RulesManagementView(ModernV2LayoutView):
    """
    Comprehensive interactive Components V2 view for managing server rules:
    - Manual editing via modal
    - Automated fetching from #rules channel (last 20 messages + embeds)
    - Full rules viewing & clearing
    - Return to parent dashboard
    """

    def __init__(
        self,
        bot: Any,
        guild: discord.Guild,
        user_id: int,
        current_rules: str = "",
        parent_view: Optional[Any] = None,
        on_update_callback: Optional[Callable[[discord.Interaction, str], Coroutine[Any, Any, None]]] = None,
        timeout: float = 300.0,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.user_id = user_id
        self.current_rules = current_rules
        self.parent_view = parent_view
        self.on_update_callback = on_update_callback
        self.showing_channel_select = False
        self.build_components()

    @property
    def db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "❌ Only the administrator who opened this menu can interact with it.", ephemeral=True
            )
            return False
        return True

    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        rules_status = (
            f"✅ **Configured** (`{len(self.current_rules):,} characters`)"
            if self.current_rules.strip()
            else "❌ **Not configured yet**"
        )

        detected_rules_ch = self.guild.rules_channel
        if not detected_rules_ch:
            detected_rules_ch = next((c for c in self.guild.text_channels if "rule" in c.name.lower()), None)
        rules_ch_str = detected_rules_ch.mention if detected_rules_ch else "*None detected*"

        header_text = (
            f"### 📜 Server Rules Manager — {self.guild.name}\n"
            f"Configure your official server rules below. These rules are automatically shared and utilized by:\n"
            f"{EMOJI_REPLYCONT} **AI Assistant Agent** (context & boundaries)\n"
            f"{EMOJI_REPLYCONT} **Support Ticket AI** (Semantic search / automated answers)\n"
            f"{EMOJI_REPLY} **Server Info (`/server`)** and dynamic placeholders\n\n"
            f"• **Current Status**: {rules_status}\n"
            f"• **Default Channel**: {rules_ch_str}"
        )
        container.add_item(discord.ui.TextDisplay(header_text))
        container.add_item(discord.ui.Separator(visible=True))

        if self.current_rules.strip():
            preview = self.current_rules[:350] + ("..." if len(self.current_rules) > 350 else "")
            container.add_item(discord.ui.TextDisplay(f"**Current Rules Preview**\n```md\n{preview}\n```"))
            container.add_item(discord.ui.Separator(visible=True))

        if self.showing_channel_select:
            row_ch = discord.ui.ActionRow()
            row_ch.add_item(RulesChannelSelect(self))
            container.add_item(row_ch)

            row_cancel = discord.ui.ActionRow()
            cancel_btn = discord.ui.Button(label="Cancel Fetch", style=discord.ButtonStyle.secondary, emoji="✖️")
            cancel_btn.callback = self._on_cancel_fetch
            row_cancel.add_item(cancel_btn)
            container.add_item(row_cancel)
        else:
            row1 = discord.ui.ActionRow()
            edit_btn = discord.ui.Button(label="Edit Manually", style=discord.ButtonStyle.primary, emoji="✏️")
            edit_btn.callback = self._on_edit_manually
            row1.add_item(edit_btn)

            fetch_btn = discord.ui.Button(label="Fetch from Channel", style=discord.ButtonStyle.secondary, emoji="📥")
            fetch_btn.callback = self._on_fetch_click
            row1.add_item(fetch_btn)

            view_btn = discord.ui.Button(label="View Full Rules", style=discord.ButtonStyle.secondary, emoji="👁️", disabled=not bool(self.current_rules.strip()))
            view_btn.callback = self._on_view_rules
            row1.add_item(view_btn)

            container.add_item(row1)

            row2 = discord.ui.ActionRow()
            clear_btn = discord.ui.Button(label="Clear Rules", style=discord.ButtonStyle.danger, emoji="🗑️", disabled=not bool(self.current_rules.strip()))
            clear_btn.callback = self._on_clear_rules
            row2.add_item(clear_btn)

            if self.parent_view:
                back_btn = discord.ui.Button(label="Back to Server Hub", style=discord.ButtonStyle.secondary, emoji="↩️")
                back_btn.callback = self._on_back
                row2.add_item(back_btn)

            if len(row2.children) > 0:
                container.add_item(row2)

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Shared Rules Database • Synced across AI & Tickets"))
        self.add_item(container)

    def build_embed(self) -> None:
        """Legacy compatibility hook."""
        return None

    async def refresh_view(self, interaction: discord.Interaction) -> None:
        self.build_components()
        if interaction.response.is_done():
            try:
                await interaction.edit_original_response(view=self)
            except Exception:
                pass
        else:
            await interaction.response.edit_message(view=self)

    async def _on_cancel_fetch(self, interaction: discord.Interaction) -> None:
        self.showing_channel_select = False
        await self.refresh_view(interaction)

    async def _on_fetch_click(self, interaction: discord.Interaction) -> None:
        self.showing_channel_select = True
        await self.refresh_view(interaction)

    async def _on_edit_manually(self, interaction: discord.Interaction) -> None:
        async def on_modal_submit(modal_interaction: discord.Interaction, new_rules: str) -> None:
            await modal_interaction.response.defer(ephemeral=True)
            db = self.db
            if db and modal_interaction.guild_id:
                await db.set_server_rules(modal_interaction.guild_id, new_rules, modal_interaction.user.id)

            self.current_rules = new_rules
            await modal_interaction.followup.send("✅ Server rules updated successfully.", ephemeral=True)

            if self.on_update_callback:
                try:
                    await self.on_update_callback(modal_interaction, new_rules)
                except Exception:
                    pass
            else:
                await self.refresh_view(modal_interaction)

        modal = GenericRulesModal(current_rules=self.current_rules, on_save_callback=on_modal_submit)
        await interaction.response.send_modal(modal)

    async def _on_view_rules(self, interaction: discord.Interaction) -> None:
        if not self.current_rules.strip():
            await interaction.response.send_message("❌ No rules currently configured.", ephemeral=True)
            return

        view = create_v2_card_view(
            title=f"Official Server Rules — {self.guild.name}",
            description=f"```md\n{self.current_rules[:3800]}\n```",
            footer=f"Total: {len(self.current_rules):,} characters",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    async def _on_clear_rules(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        db = self.db
        if db and interaction.guild_id:
            await db.set_server_rules(interaction.guild_id, "", interaction.user.id)

        self.current_rules = ""
        await interaction.followup.send("🗑️ Server rules cleared.", ephemeral=True)

        if self.on_update_callback:
            try:
                await self.on_update_callback(interaction, "")
            except Exception:
                pass
        else:
            await self.refresh_view(interaction)

    async def _on_back(self, interaction: discord.Interaction) -> None:
        if self.parent_view:
            await interaction.response.defer()
            # If parent view has its own embed builder or refresh method, invoke it
            if hasattr(self.parent_view, "build_server_embed_and_view"):
                cog = self.bot.get_cog("ServerCommands")
                if cog:
                    embed, view = await cog.build_server_embed_and_view(self.guild)
                    await interaction.edit_original_response(embed=embed, view=view)
                    return
            elif hasattr(self.parent_view, "build_embed"):
                embed = await self.parent_view.build_embed(self.guild)
                if hasattr(self.parent_view, "refresh_controls"):
                    self.parent_view.refresh_controls()
                await interaction.edit_original_response(embed=embed, view=self.parent_view)
                return
            elif hasattr(self.parent_view, "refresh_dashboard"):
                await self.parent_view.refresh_dashboard(interaction)
                return
            await interaction.edit_original_response(view=self.parent_view)
        else:
            await interaction.response.send_message("Closed rules manager.", ephemeral=True)
