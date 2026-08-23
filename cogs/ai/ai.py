import io
import time
import mimetypes
import re
from datetime import datetime, timezone, timedelta
import asyncio
from collections import defaultdict, deque
from typing import Dict, List, Tuple, Any, Optional, Union
import discord
from discord import app_commands
from discord.ext import commands
from google.genai import types

import hyperparams
from config import config
from utils.rate_limiter import ai_cooldown, command_cooldown, GlobalRateLimiter
from utils.llm import LLMHelper, build_dynamic_system_prompt
from utils.agent import AgentRunner, ToolContext
from utils.agent.registry import SUBAGENTS
from utils.memory_manager import update_memory
from utils.response_logger import ResponseLogger

from utils.agent.tools.moderation_tools import build_staged_actions_embed
from utils.agent.tools.planning_tools import PlanState, build_plan_embed_and_file
from utils.agent.tools.image_tools import build_image_attachment_embed
from utils.transcriber import AudioTranscriber, get_audio_attachments, MAX_AUDIO_SIZE_BYTES
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_view,
    create_v2_card_container,
)

MEMORY_TRIGGER = 20
INACTIVITY_SECONDS = 5 * 60

DISCORD_TOKEN_REGEX = re.compile(r"[A-Za-z0-9_-]{24,28}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,38}")
GEMINI_KEY_REGEX = re.compile(r"AIzaSy[A-Za-z0-9_-]{33}")


def sanitize_ai_output(text: str) -> str:
    """
    Sanitizes AI-generated output text before sending to Discord channels or DMs:
    1. Neutralizes @everyone and @here pings via zero-width space insertion.
    2. Escapes raw mass role mentions to prevent unauthorized pings.
    3. Redacts Discord Bot tokens and Google Gemini API keys.
    4. Redacts explicit environment secrets if present.
    """
    if not text:
        return text

    sanitized = text

    # 1. Neutralize @everyone and @here mentions
    sanitized = re.sub(r"@(everyone|here)", lambda m: f"@{chr(8203)}{m.group(1)}", sanitized, flags=re.IGNORECASE)

    # 2. Redact discord bot tokens
    sanitized = DISCORD_TOKEN_REGEX.sub("[REDACTED_DISCORD_TOKEN]", sanitized)
    # 3. Redact Gemini API keys
    sanitized = GEMINI_KEY_REGEX.sub("[REDACTED_GEMINI_KEY]", sanitized)

    # 4. Redact known environment variables from config
    for secret in [getattr(config, "DISCORD_TOKEN", None), getattr(config, "GOOGLE_LLM_API", None), getattr(config, "GROQ_API_KEY", None)]:
        if secret and len(secret) >= 12 and secret in sanitized:
            sanitized = sanitized.replace(secret, "[REDACTED_SECRET]")

    # 4. Strip markdown image links / Pollinations URLs so Discord does not render duplicate link embeds
    sanitized = re.sub(r"!?\[[^\]]*\]\(https?://(?:gen\.)?pollinations\.ai/[^)]+\)", "", sanitized, flags=re.IGNORECASE)
    sanitized = re.sub(r"https?://(?:gen\.)?pollinations\.ai/image/\S+", "", sanitized, flags=re.IGNORECASE)
    sanitized = re.sub(r"\n{3,}", "\n\n", sanitized).strip()

    return sanitized


def split_discord_message(text: str, max_chars: int = 1900) -> List[str]:
    """
    Splits long AI markdown text into safe chunks (<2000 chars) while preserving
    code fence integrity (closing and reopening ``` blocks across messages).
    """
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


class ThrottledEmbedStreamer:
    """Debounces progress embed updates to respect Discord rate limits (max 1 edit per 600ms)."""

    def __init__(self, edit_coro: Any, interval: float = 0.6):
        self.edit_coro = edit_coro
        self.interval = interval
        self.last_update = 0.0
        self.pending_embeds: Optional[List[discord.Embed]] = None
        self.flush_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    async def _delayed_flush(self):
        await asyncio.sleep(self.interval)
        async with self._lock:
            if self.pending_embeds is not None:
                to_send = self.pending_embeds
                self.pending_embeds = None
                self.last_update = asyncio.get_event_loop().time()
                try:
                    await self.edit_coro(to_send)
                except Exception:
                    pass

    async def push(self, embeds: List[discord.Embed]):
        async with self._lock:
            now = asyncio.get_event_loop().time()
            if now - self.last_update >= self.interval and (self.flush_task is None or self.flush_task.done()):
                self.last_update = now
                self.pending_embeds = None
                try:
                    await self.edit_coro(embeds)
                except Exception:
                    pass
            else:
                self.pending_embeds = embeds
                if self.flush_task is None or self.flush_task.done():
                    self.flush_task = asyncio.create_task(self._delayed_flush())

    async def flush(self, embeds: Optional[List[discord.Embed]] = None):
        if self.flush_task and not self.flush_task.done():
            self.flush_task.cancel()
        to_send = embeds if embeds is not None else self.pending_embeds
        if to_send is not None:
            self.pending_embeds = None
            try:
                await self.edit_coro(to_send)
            except Exception:
                pass


def build_agent_embeds(agent_steps: Dict[str, List[str]], finished: bool = False) -> List[discord.Embed]:
    """Constructs separate, dedicated Discord embeds for each active sub-agent."""
    from utils.agent.registry import SUBAGENTS

    if not agent_steps:
        initial_embed = discord.Embed(
            title="Multi-Agent Execution",
            description="*Initializing agent reasoning loop...*",
            color=COLOR_DEFAULT,
        )
        return [initial_embed]

    embeds: List[discord.Embed] = []
    for subagent_id, lines in agent_steps.items():
        meta = SUBAGENTS.get(subagent_id, SUBAGENTS.get("general", {}))
        title_name = meta.get("title", meta.get("name", "Agent"))
        color = COLOR_DEFAULT

        status_suffix = " — Completed" if finished else " — Working..."
        embed_title = f"{title_name}{status_suffix}"

        description_text = "\n".join(f"• {line}" for line in lines)
        if len(description_text) > 4000:
            description_text = description_text[:4000] + "\n• *(additional steps truncated)*"

        embed = discord.Embed(
            title=embed_title,
            description=description_text,
            color=color,
        )
        embeds.append(embed)

    return embeds[:10]

def build_progress_embed(steps: List[str], finished: bool = False) -> discord.Embed:
    """Fallback single-embed constructor."""
    lines = "\n".join(f"• {s}" for s in steps)
    status_title = "Multi-Agent Execution Log — Completed" if finished else "Multi-Agent Reasoning & Execution Log"
    embed = discord.Embed(
        title=status_title,
        description=lines or "*Initializing ReAct agent loop...*",
        color=COLOR_DEFAULT,
    )
    return embed

def get_next_midnight_ts() -> int:
    now_utc = datetime.now(timezone.utc)
    next_midnight = (now_utc + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(next_midnight.timestamp())

def build_limit_view(usage_info: Dict[str, Any]) -> ModernV2LayoutView:
    from utils.ui import EMOJI_REPLY, EMOJI_REPLYCONT
    ts = get_next_midnight_ts()
    tokens_used = usage_info.get("tokens_used", 0)
    max_limit = usage_info.get("max_limit", hyperparams.USER_DAILY_TOKEN_LIMIT)

    return create_v2_card_view(
        title="AI Token Limit Reached",
        description=(
            f"You have exhausted your daily AI token allowance.\n\n"
            f"{EMOJI_REPLYCONT} **Daily Tokens Used**: `{tokens_used:,}` / `{max_limit:,}`\n"
            f"{EMOJI_REPLY} **Daily Quota Resets**: <t:{ts}:R> (at 00:00 UTC)"
        ),
        accent_color=COLOR_DEFAULT,
    )


build_limit_embed = build_limit_view


class AIUsageView(ModernV2LayoutView):
    """Components V2 LayoutView for /ai usage showing daily token quota."""

    def __init__(self, db: Any, author_id: int, usage_info: Dict[str, Any], avatar_url: str):
        super().__init__(timeout=180.0)
        self.db = db
        self.author_id = author_id
        self.usage_info = usage_info
        self.avatar_url = avatar_url
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        tokens_used = self.usage_info.get("tokens_used", 0)
        max_limit = self.usage_info.get("max_limit", hyperparams.USER_DAILY_TOKEN_LIMIT)
        daily_remaining = max(0, max_limit - tokens_used)

        pct = min(100, int((tokens_used / max_limit) * 100)) if max_limit > 0 else 0
        filled = min(10, int(round((tokens_used / max_limit) * 10))) if max_limit > 0 else 0
        progress_bar = f"`[{'█' * filled}{'░' * (10 - filled)}]` {pct}%"
        ts = get_next_midnight_ts()

        fields = [
            ("Today's Daily Usage", f"`{tokens_used:,}` / `{max_limit:,}` tokens", True),
            ("Remaining Daily Quota", f"`{daily_remaining:,}` tokens", True),
            ("Daily Quota Progress", progress_bar, False),
            ("Daily Quota Resets", f"<t:{ts}:R> (00:00 UTC)", False),
        ]

        container = create_v2_card_container(
            title="AI Token Usage & Allowance",
            fields=fields,
            thumbnail_url=self.avatar_url,
            accent_color=COLOR_DEFAULT,
        )
        self.add_item(container)

def build_warning_view(max_limit: int, current_used: int) -> ModernV2LayoutView:
    from utils.ui import EMOJI_REPLY, EMOJI_REPLYCONT
    ts = get_next_midnight_ts()
    pct = min(100, int((current_used / max_limit) * 100))
    return create_v2_card_view(
        title="Daily AI Token Quota Warning (80% Used)",
        description=(
            f"You have used **{current_used:,} / {max_limit:,} tokens** ({pct}%) today.\n"
            f"{EMOJI_REPLYCONT} **Remaining Tokens**: `{max(0, max_limit - current_used):,}`\n"
            f"{EMOJI_REPLY} **Quota Resets**: <t:{ts}:R>"
        ),
        accent_color=COLOR_DEFAULT,
    )


build_warning_embed = build_warning_view


async def extract_message_images(message: discord.Message) -> List[Tuple[bytes, str]]:
    """Extract image byte payloads and mime types from message attachments."""
    images = []
    for att in message.attachments:
        if att.content_type and att.content_type.startswith("image/"):
            try:
                data = await att.read()
                mime = att.content_type or mimetypes.guess_type(att.filename)[0] or "image/png"
                images.append((data, mime))
            except Exception:
                pass
    return images


async def extract_message_audio_transcription(message: discord.Message) -> Optional[str]:
    """Transcribe any voice notes or audio files attached to a message using Groq Whisper."""
    audio_atts = get_audio_attachments(message)
    if not audio_atts:
        return None

    transcriptions = []
    for att in audio_atts:
        if att.size > MAX_AUDIO_SIZE_BYTES:
            continue
        try:
            audio_bytes = await att.read()
            res = await AudioTranscriber.transcribe_bytes(
                audio_bytes=audio_bytes,
                filename=att.filename,
                content_type=att.content_type,
            )
            if res.get("success") and res.get("text"):
                transcriptions.append(res["text"].strip())
        except Exception:
            pass

    if transcriptions:
        return "\n".join(transcriptions)
    return None


class AIConfirmationView(ModernV2LayoutView):
    """Interactive Components V2 confirmation buttons for audio messages sent to Dexel AI."""

    def __init__(self, author_id: int, audio_text: str = "", timeout: float = 120.0):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.audio_text = audio_text
        self.confirmed: Optional[bool] = None
        self._build_layout()

    def _build_layout(self, status: Optional[str] = None) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("## Voice Message Transcribed"))

        desc = f"**You said:**\n> {self.audio_text[:3500]}\n\n" if self.audio_text else ""
        if status == "cancelled":
            desc += "*Request cancelled.*"
        elif status == "timeout":
            desc += "*Confirmation timed out.*"
        elif status == "confirmed":
            desc += "*Processing request with Dexel AI...*"
        else:
            desc += "*Would you like Dexel AI to process this request?*"

        container.add_item(discord.ui.TextDisplay(desc))

        if status is None:
            container.add_item(discord.ui.Separator(visible=True))
            row = discord.ui.ActionRow()
            yes_btn = discord.ui.Button(label="Yes", emoji="✅", style=discord.ButtonStyle.success)
            yes_btn.callback = self._on_confirm
            row.add_item(yes_btn)

            no_btn = discord.ui.Button(label="No", emoji="❌", style=discord.ButtonStyle.danger)
            no_btn.callback = self._on_cancel
            row.add_item(no_btn)
            container.add_item(row)

        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the author of this audio message can confirm or cancel.",
                ephemeral=True,
            )
            return False
        return True

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        self.confirmed = True
        self._build_layout("confirmed")
        self.stop()
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            pass

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        self.confirmed = False
        self._build_layout("cancelled")
        self.stop()
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            pass


class AIChat(commands.GroupCog, name="ai", description="Configure AI chat, check token usage, and interact with Dexel AI"):
    """Autonomous ReAct AI channel chat, DM chat, and configuration cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # In-memory ephemeral multi-turn chat session state per channel/DM
        self.chat_sessions: Dict[int, deque[types.Content]] = defaultdict(lambda: deque(maxlen=20))
        self.user_pending: Dict[Tuple[int, int], List[str]] = defaultdict(list)
        self.user_counter: Dict[Tuple[int, int], int] = defaultdict(int)
        self.inactivity_tasks: Dict[Tuple[int, int], asyncio.Task] = {}
        self.memory_cache: Dict[int, str] = {}
        self.active_plans: Dict[int, PlanState] = {}
        self.llm = LLMHelper()
        self.agent = AgentRunner()

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    async def _inactivity_timer(self, user_key: Tuple[int, int], user_id: int) -> None:
        await asyncio.sleep(INACTIVITY_SECONDS)
        self.inactivity_tasks.pop(user_key, None)
        if self.user_pending.get(user_key):
            await self._trigger_memory_update(user_key, user_id)

    async def _trigger_memory_update(self, user_key: Tuple[int, int], user_id: int) -> None:
        pending = self.user_pending.get(user_key, [])
        if not pending:
            return

        try:
            snapshot = pending.copy()
            self.user_pending[user_key] = []
            self.user_counter[user_key] = 0

            task = self.inactivity_tasks.pop(user_key, None)
            if task and not task.done():
                task.cancel()

            db = await self._get_db()
            current_memory = self.memory_cache.get(user_id, "")
            new_memory = await update_memory(self.llm, db, user_id, snapshot, current_memory)
            self.memory_cache[user_id] = new_memory
        except Exception as e:
            print(f"[AIChat] Background memory extraction failed for user {user_id}: {e}")

    async def handle_plan_approval(self, plan: PlanState, ctx: ToolContext) -> None:
        """Called when a user clicks 'Approve Plan'."""
        plan.status = "in_progress"
        plan.current_phase = 1
        self.active_plans[ctx.channel_id] = plan
        await self.run_plan_batch_turn(plan, ctx)

    async def handle_plan_comment(
        self,
        plan: PlanState,
        comment: str,
        ctx: ToolContext,
        interaction: Optional[discord.Interaction] = None,
    ) -> None:
        """Called when a user submits comments/adjustments on an implementation plan."""
        db = await self._get_db()
        user_memory = await db.get_user_memory(ctx.author_id) if db else ""
        system_instruction = await build_dynamic_system_prompt(
            db=db,
            guild=ctx.guild,
            user=ctx.author,
            user_memory=user_memory,
        )

        revision_prompt = (
            f"The user reviewed the proposed Implementation Plan '{plan.title}' and submitted the following comment/adjustment:\n\n"
            f'"{comment}"\n\n'
            f"Please inspect their requested changes, adjust the plan accordingly, and call 'propose_implementation_plan' with the updated title, summary, phases breakdown, and full markdown document."
        )

        new_ctx = ToolContext(
            bot=self.bot,
            guild=ctx.guild,
            channel=ctx.channel,
            author=ctx.author,
            db=db,
        )

        chat_history = list(self.chat_sessions[ctx.channel_id])
        async with ctx.channel.typing():
            response_text, tokens, updated_contents = await self.agent.run(
                ctx=new_ctx,
                user_prompt=revision_prompt,
                system_instruction=system_instruction,
                chat_history=chat_history,
            )
            if updated_contents:
                self.chat_sessions[ctx.channel_id] = deque(updated_contents, maxlen=20)

            updated_plan: Optional[PlanState] = new_ctx.extra.get("proposed_plan")
            if updated_plan:
                self.active_plans[ctx.channel_id] = updated_plan
                embed, md_file = build_plan_embed_and_file(updated_plan, ctx.author.display_name)
                kwargs = {"embed": embed, "file": md_file}
                if new_ctx.attached_view:
                    kwargs["view"] = new_ctx.attached_view

                sent = None
                if interaction:
                    sent = await interaction.followup.send(
                        content="📝 **Implementation Plan revised based on your feedback:**",
                        **kwargs,
                    )
                else:
                    sent = await ctx.channel.send(
                        content="📝 **Implementation Plan revised based on your feedback:**",
                        **kwargs,
                    )
                if new_ctx.attached_view and hasattr(new_ctx.attached_view, "message") and sent:
                    new_ctx.attached_view.message = sent
            else:
                msg_content = response_text or "Updated plan feedback processed."
                if interaction:
                    await interaction.followup.send(content=msg_content)
                else:
                    await ctx.channel.send(content=msg_content)

    async def run_plan_batch_turn(self, plan: PlanState, ctx: ToolContext) -> None:
        """Executes a phased turn for an approved Implementation Plan."""
        await asyncio.sleep(1.0)
        db = await self._get_db()
        if db:
            usage_info = await db.get_daily_token_usage(ctx.author_id)
            if usage_info["tokens_used"] >= usage_info["max_limit"]:
                limit_view = build_limit_view(usage_info)
                await ctx.channel.send(view=limit_view)
                return
        else:
            usage_info = {"tokens_used": 0, "max_limit": hyperparams.USER_DAILY_TOKEN_LIMIT}

        user_memory = await db.get_user_memory(ctx.author_id) if db else ""
        pre_prompt = None
        persona = None
        disabled_categories = []
        if ctx.guild:
            config_row = await db.get_ai_config(ctx.guild.id) if db else None
            if config_row:
                pre_prompt = config_row.get("pre_prompt")
                persona = config_row.get("persona")
                if not config_row.get("tools_web_search", True):
                    disabled_categories.extend(["external", "research"])
                if not config_row.get("tools_admin", True):
                    disabled_categories.extend(["admin", "server_admin"])
                if not config_row.get("tools_moderation", True):
                    disabled_categories.append("moderation")

        system_instruction = await build_dynamic_system_prompt(
            db=db,
            guild=ctx.guild,
            user=ctx.author,
            pre_prompt=pre_prompt,
            persona=persona,
            user_memory=user_memory,
        )

        new_ctx = ToolContext(
            bot=self.bot,
            guild=ctx.guild,
            channel=ctx.channel,
            author=ctx.author,
            db=db,
        )

        completed_summary = "\n".join(f"{act}" for act in plan.completed_actions) if plan.completed_actions else "None yet."
        phase_info = ""
        if plan.phases and 0 < plan.current_phase <= len(plan.phases):
            p = plan.phases[plan.current_phase - 1]
            phase_info = f"\nTarget Phase {plan.current_phase}: {p.get('name', '')} - {p.get('description', '')}"
            phase_items = p.get("items", [])
            if phase_items:
                phase_info += "\nPlanned Actions in this Phase:\n" + "\n".join(f"  • {item}" for item in phase_items)
        elif plan.current_phase > plan.total_phases:
            phase_info = f"\nAll {plan.total_phases} planned phases have been executed on Discord. Conclude and summarize the completed implementation plan."

        batch_prompt = (
            f"📋 [APPROVED IMPLEMENTATION PLAN EXECUTION - PHASE {min(plan.current_phase, plan.total_phases)}/{plan.total_phases}]\n"
            f"Title: {plan.title}\n"
            f"{phase_info}\n\n"
            f"Full Approved Plan:\n{plan.markdown_content}\n\n"
            f"Already Completed Actions on Discord:\n{completed_summary}\n\n"
            f"INSTRUCTIONS:\n"
            f"1. MAXIMIZE CONCURRENT STAGING: Call ALL staging tools for every independent action in Phase {plan.current_phase} simultaneously in parallel in this turn (e.g. stage all categories, roles, or channels for this phase at once). Do NOT stage only 1 action when multiple independent actions are ready.\n"
            f"2. Ensure all actions in this phase are executable now with entities created in prior phases.\n"
            f"3. If all phases and requirements of the Implementation Plan are already 100% completed on Discord, do NOT stage any more tools. Instead, summarize clearly and comprehensively everything that was created and configured across all phases to conclude the plan."
        )

        batch_steps = defaultdict(list)
        batch_progress_msg = None

        async def _edit_batch_progress(embs):
            nonlocal batch_progress_msg
            if batch_progress_msg is None:
                batch_progress_msg = await ctx.channel.send(embeds=embs)
            else:
                await batch_progress_msg.edit(embeds=embs)

        streamer = ThrottledEmbedStreamer(_edit_batch_progress)

        async def on_batch_progress(event):
            if isinstance(event, dict):
                subagent_id = event.get("subagent_id", "general")
                line = event.get("line", str(event))
                batch_steps[subagent_id].append(line)
            else:
                batch_steps["general"].append(str(event))
            prog_embeds = build_agent_embeds(batch_steps, finished=False)
            await streamer.push(prog_embeds)

        start_time = time.perf_counter()
        chat_history = list(self.chat_sessions[ctx.channel_id])
        async with ctx.channel.typing():
            response_text, tokens, updated_contents = await self.agent.run(
                ctx=new_ctx,
                user_prompt=batch_prompt,
                system_instruction=system_instruction,
                chat_history=chat_history,
                disabled_categories=disabled_categories if disabled_categories else None,
                status_callback=on_batch_progress,
            )
            if updated_contents:
                self.chat_sessions[ctx.channel_id] = deque(updated_contents, maxlen=20)
            latency_ms = (time.perf_counter() - start_time) * 1000

            if batch_steps:
                final_prog_embeds = build_agent_embeds(batch_steps, finished=True)
                await streamer.flush(final_prog_embeds)

            if tokens > 0 and db:
                await db.add_token_usage(ctx.author_id, tokens)

            embeds_to_send = []
            if getattr(new_ctx, "staged_actions", None):
                plan_embed = build_staged_actions_embed(new_ctx)
                plan_embed.title = f"⚡ Action Plan (Phase {plan.current_phase}/{plan.total_phases}) — Staged Executables"
                embeds_to_send.append(plan_embed)

                from utils.agent.tools.moderation_tools import BatchActionPlanView
                new_view = BatchActionPlanView(new_ctx, plan_state=plan, phase_number=plan.current_phase)
                sent = await ctx.channel.send(content=response_text if response_text.strip() else None, embeds=embeds_to_send, view=new_view)
                new_view.message = sent
            else:
                plan.status = "completed"
                self.active_plans.pop(ctx.channel_id, None)

                from utils.agent.tools.moderation_tools import UndoActionPlanView
                undo_plan_view = UndoActionPlanView(new_ctx, plan.rollback_actions) if plan.rollback_actions else None

                all_actions_summary = "\n".join(plan.completed_actions) if plan.completed_actions else "All requested actions applied."
                complete_embed = discord.Embed(
                    title=f"Implementation Plan Completed End-to-End: {plan.title}",
                    description=(
                        f"All phases of the implementation plan have been executed successfully!\n\n"
                        f"**Summary of Executed Changes:**\n"
                        + all_actions_summary
                    ),
                    color=COLOR_DEFAULT,
                )
                complete_embed.set_footer(text="Dexel Server Management Engine • 15m Undo Window Available")
                embeds_to_send.append(complete_embed)
                sent = await ctx.channel.send(
                    content=response_text if response_text.strip() else None,
                    embeds=embeds_to_send,
                    view=undo_plan_view if undo_plan_view else discord.utils.MISSING,
                )
                if undo_plan_view and sent:
                    undo_plan_view.message = sent



            asyncio.create_task(
                ResponseLogger.log_ai_response(
                    self.bot,
                    user=ctx.author,
                    channel=ctx.channel,
                    guild=ctx.guild,
                    prompt_text=batch_prompt,
                    response_text=response_text,
                    execution_time_ms=latency_ms,
                )
            )

    async def run_followup_turn(self, ctx: ToolContext, executed_actions: Optional[List[str]] = None) -> None:
        """Automatically executes a follow-up turn when the user executes a staged action plan."""
        # 1. Wait a moment for Discord UI state to settle
        await asyncio.sleep(1.5)

        # 2. Check token limit
        db = await self._get_db()
        if db:
            usage_info = await db.get_daily_token_usage(ctx.author.id)
            if usage_info["tokens_used"] >= usage_info["max_limit"]:
                limit_view = build_limit_view(usage_info)
                await ctx.channel.send(view=limit_view)
                return
        else:
            usage_info = {"tokens_used": 0, "max_limit": hyperparams.USER_DAILY_TOKEN_LIMIT}

        # 3. Load user memory and build system instruction
        user_id = ctx.author.id
        user_memory = await db.get_user_memory(user_id) if db else ""
        
        pre_prompt = None
        persona = None
        disabled_categories = []
        if ctx.guild:
            config_row = await db.get_ai_config(ctx.guild.id) if db else None
            if config_row:
                pre_prompt = config_row.get("pre_prompt")
                persona = config_row.get("persona")
                if not config_row.get("tools_web_search", True):
                    disabled_categories.extend(["external", "research"])
                if not config_row.get("tools_admin", True):
                    disabled_categories.extend(["admin", "server_admin"])
                if not config_row.get("tools_moderation", True):
                    disabled_categories.append("moderation")

        system_instruction = await build_dynamic_system_prompt(
            db=db,
            guild=ctx.guild,
            user=ctx.author,
            pre_prompt=pre_prompt,
            persona=persona,
            user_memory=user_memory,
        )

        # 4. Create new clean context for the next turn
        new_ctx = ToolContext(
            bot=self.bot,
            guild=ctx.guild,
            channel=ctx.channel,
            author=ctx.author,
            db=db,
        )

        history = list(self.chat_sessions[ctx.channel_id])

        actions_summary = "\n".join(f"- {act}" for act in executed_actions) if executed_actions else "Staged actions executed successfully."

        followup_prompt = (
            f"🤖 [System Notification: The user clicked 'Execute' and the staged Action Plan has been executed on Discord.\n"
            f"Executed Actions:\n{actions_summary}\n\n"
            f"INSTRUCTIONS:\n"
            f"1. Tell the user what actions were executed on Discord and confirm the updated state.\n"
            f"2. If the user's overall goal requires dependent follow-up actions (actions that depended on the entities just created), stage the next batch of simultaneous actions now.\n"
            f"3. If all actions for the user's request are 100% completed, provide a concise, friendly confirmation summarizing everything that was done.]"
        )

        followup_progress_msg = None
        followup_steps = defaultdict(list)

        async def _edit_followup_progress(embs):
            nonlocal followup_progress_msg
            if followup_progress_msg is None:
                followup_progress_msg = await ctx.channel.send(embeds=embs)
            else:
                await followup_progress_msg.edit(embeds=embs)

        streamer = ThrottledEmbedStreamer(_edit_followup_progress)

        async def on_followup_progress(event):
            if isinstance(event, dict):
                subagent_id = event.get("subagent_id", "general")
                line = event.get("line", str(event))
                followup_steps[subagent_id].append(line)
            else:
                followup_steps["general"].append(str(event))
            prog_embeds = build_agent_embeds(followup_steps, finished=False)
            await streamer.push(prog_embeds)

        # 5. Run the agent runner
        start_time = time.perf_counter()
        async with ctx.channel.typing():
            response_text, tokens, updated_contents = await self.agent.run(
                ctx=new_ctx,
                user_prompt=followup_prompt,
                system_instruction=system_instruction,
                chat_history=list(history),
                disabled_categories=disabled_categories if disabled_categories else None,
                status_callback=on_followup_progress,
            )
            if updated_contents:
                self.chat_sessions[ctx.channel_id] = deque(updated_contents, maxlen=20)
            latency_ms = (time.perf_counter() - start_time) * 1000

            if followup_steps:
                final_prog_embeds = build_agent_embeds(followup_steps, finished=True)
                await streamer.flush(final_prog_embeds)

            new_total = usage_info["tokens_used"]
            if tokens > 0 and db:
                new_total = await db.add_token_usage(ctx.author.id, tokens)

            warning_embed = None
            if usage_info["tokens_used"] < 0.8 * usage_info["max_limit"] and new_total >= 0.8 * usage_info["max_limit"]:
                warning_embed = build_warning_embed(usage_info["max_limit"], new_total)

            embeds_to_send = []
            if getattr(new_ctx, "staged_actions", None):
                plan_embed = build_staged_actions_embed(new_ctx)
                embeds_to_send.append(plan_embed)

            generated_images = new_ctx.extra.get("generated_images", [])
            image_files: List[discord.File] = []
            image_embeds: List[discord.Embed] = []
            for i, img in enumerate(generated_images):
                if img.get("bytes"):
                    filename = f"dexel_image_{i+1}.jpg"
                    image_files.append(discord.File(io.BytesIO(img["bytes"]), filename=filename))
                    image_embeds.append(build_image_attachment_embed(img, filename))

            if image_embeds:
                embeds_to_send.extend(image_embeds)

            sanitized_response = sanitize_ai_output(response_text)
            chunks = split_discord_message(sanitized_response, max_chars=1900) if sanitized_response.strip() else [""]
            for idx, chunk in enumerate(chunks):
                is_last = (idx == len(chunks) - 1)
                view_to_attach = new_ctx.attached_view if (is_last and new_ctx.attached_view) else discord.utils.MISSING
                embeds_to_attach = embeds_to_send if (is_last and embeds_to_send) else []

                send_kwargs = {
                    "content": chunk if chunk else None,
                    "allowed_mentions": discord.AllowedMentions.none(),
                }
                if embeds_to_attach:
                    send_kwargs["embeds"] = embeds_to_attach
                if view_to_attach is not discord.utils.MISSING:
                    send_kwargs["view"] = view_to_attach
                if is_last and image_files:
                    send_kwargs["files"] = image_files

                sent = await ctx.channel.send(**send_kwargs)
                if is_last and new_ctx.attached_view and hasattr(new_ctx.attached_view, "message"):
                    new_ctx.attached_view.message = sent



            if warning_embed:
                await ctx.channel.send(view=warning_embed)

            asyncio.create_task(
                ResponseLogger.log_ai_response(
                    self.bot,
                    user=ctx.author,
                    channel=ctx.channel,
                    guild=ctx.guild,
                    prompt_text=followup_prompt,
                    response_text=response_text,
                    execution_time_ms=latency_ms,
                )
            )

    @app_commands.command(name="usage", description="View your daily AI token usage and limits")
    @command_cooldown(1, 3.0)
    async def usage(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db = await self._get_db()
        if not db:
            await interaction.followup.send("Database service unavailable.", ephemeral=True)
            return

        usage_info = await db.get_daily_token_usage(interaction.user.id)
        view = AIUsageView(
            db=db,
            author_id=interaction.user.id,
            usage_info=usage_info,
            avatar_url=interaction.user.display_avatar.url,
        )
        await interaction.followup.send(view=view)

    @app_commands.command(name="chat", description="Chat directly with Dexel AI Agent (with tool execution)")
    @ai_cooldown(user_rate=1, user_per=2.0)
    @app_commands.describe(prompt="Your prompt or task for Dexel Agent")
    async def chat(self, interaction: discord.Interaction, prompt: str) -> None:
        await interaction.response.defer()
        db = await self._get_db()
        if db:
            usage_info = await db.get_daily_token_usage(interaction.user.id)
            if usage_info["tokens_used"] >= usage_info["max_limit"]:
                limit_view = build_limit_view(usage_info)
                await interaction.followup.send(view=limit_view)
                return
        else:
            usage_info = {"tokens_used": 0, "max_limit": hyperparams.USER_DAILY_TOKEN_LIMIT}

        user_memory = await db.get_user_memory(interaction.user.id) if db else ""
        system_instruction = await build_dynamic_system_prompt(
            db=db,
            guild=interaction.guild,
            user=interaction.user,
            user_memory=user_memory,
        )

        ctx = ToolContext(
            bot=self.bot,
            guild=interaction.guild,
            channel=interaction.channel,
            author=interaction.user,
            interaction=interaction,
            db=db,
        )

        agent_steps: Dict[str, List[str]] = defaultdict(list)
        streamer = ThrottledEmbedStreamer(lambda embs: interaction.edit_original_response(embeds=embs))

        async def on_progress(event: Union[Dict[str, Any], str]):
            if isinstance(event, dict):
                subagent_id = event.get("subagent_id", "general")
                line = event.get("line", str(event))
                agent_steps[subagent_id].append(line)
            else:
                agent_steps["general"].append(str(event))
            prog_embeds = build_agent_embeds(agent_steps, finished=False)
            await streamer.push(prog_embeds)

        start_time = time.perf_counter()
        history = list(self.chat_sessions[interaction.channel_id])
        response_text, tokens, updated_contents = await self.agent.run(
            ctx=ctx,
            user_prompt=prompt,
            system_instruction=system_instruction,
            chat_history=history,
            status_callback=on_progress,
        )
        if updated_contents:
            self.chat_sessions[interaction.channel_id] = deque(updated_contents, maxlen=20)
        latency_ms = (time.perf_counter() - start_time) * 1000

        # Mark execution log as complete in the original message
        if agent_steps:
            final_prog_embeds = build_agent_embeds(agent_steps, finished=True)
            await streamer.flush(final_prog_embeds)

        new_total = usage_info["tokens_used"]
        if tokens > 0 and db:
            new_total = await db.add_token_usage(interaction.user.id, tokens)

        # Check 80% warning threshold
        warning_embed = None
        if usage_info["tokens_used"] < 0.8 * usage_info["max_limit"] and new_total >= 0.8 * usage_info["max_limit"]:
            warning_embed = build_warning_embed(usage_info["max_limit"], new_total)

        embeds_to_send: List[discord.Embed] = []
        if len(response_text) <= 4000 and response_text.strip():
            embeds_to_send.append(discord.Embed(description=response_text, color=COLOR_DEFAULT))

        proposed_plan: Optional[PlanState] = ctx.extra.get("proposed_plan")
        plan_file: Optional[discord.File] = None
        if proposed_plan:
            self.active_plans[interaction.channel_id] = proposed_plan
            p_embed, plan_file = build_plan_embed_and_file(proposed_plan, interaction.user.display_name)
            embeds_to_send.append(p_embed)

        if getattr(ctx, "staged_actions", None):
            plan_embed = build_staged_actions_embed(ctx)
            embeds_to_send.append(plan_embed)

        generated_images = ctx.extra.get("generated_images", [])
        image_files: List[discord.File] = []
        image_embeds: List[discord.Embed] = []
        for i, img in enumerate(generated_images):
            if img.get("bytes"):
                filename = f"dexel_image_{i+1}.jpg"
                image_files.append(discord.File(io.BytesIO(img["bytes"]), filename=filename))
                image_embeds.append(build_image_attachment_embed(img, filename))

        if image_embeds:
            embeds_to_send.extend(image_embeds)

        kwargs = {}
        if ctx.attached_view:
            kwargs["view"] = ctx.attached_view
        if plan_file:
            kwargs["file"] = plan_file
        elif image_files:
            kwargs["files"] = image_files

        sent_msg = None
        if not agent_steps:
            if embeds_to_send:
                sent_msg = await interaction.edit_original_response(content=None, embeds=embeds_to_send, **kwargs)
            else:
                sent_msg = await interaction.edit_original_response(content=response_text[:2000], embed=None, **kwargs)
        else:
            if embeds_to_send:
                sent_msg = await interaction.followup.send(embeds=embeds_to_send, **kwargs)
            else:
                sent_msg = await interaction.followup.send(content=response_text[:2000], **kwargs)

        if sent_msg and ctx.attached_view and hasattr(ctx.attached_view, "message"):
            ctx.attached_view.message = sent_msg

        if warning_embed:
            await interaction.followup.send(view=warning_embed, ephemeral=True)

        asyncio.create_task(
            ResponseLogger.log_ai_response(
                self.bot,
                user=interaction.user,
                channel=interaction.channel,
                guild=interaction.guild,
                prompt_text=prompt,
                response_text=response_text,
                execution_time_ms=latency_ms,
            )
        )

    @app_commands.command(name="setup", description="Open the interactive AI Control Center and Dashboard")
    @command_cooldown(1, 3.0)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def setup(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=False)
        if not interaction.guild_id or not interaction.guild:
            await interaction.followup.send("This command must be run in a server.", ephemeral=True)
            return

        db = await self._get_db()
        if not db:
            await interaction.followup.send("Database service unavailable.", ephemeral=True)
            return

        ai_config = await db.get_ai_config(interaction.guild_id)
        usage_info = await db.get_daily_token_usage(interaction.user.id)
        about_text = await db.get_server_info_text(interaction.guild_id)
        rules_text = await db.get_server_rules(interaction.guild_id)
        faqs = await db.get_ticket_faqs(interaction.guild_id)

        from cogs.ai.ai_ui import AISetupDashboardView

        view = AISetupDashboardView(
            bot=self.bot,
            guild=interaction.guild,
            db=db,
            author_id=interaction.user.id,
            ai_config=ai_config,
            usage_info=usage_info,
            about_text=about_text,
            rules_text=rules_text,
            faqs=faqs,
        )

        sent = await interaction.followup.send(view=view)
        view.message = sent

    @app_commands.command(name="reset", description="Clear and reset the AI conversation context")
    @command_cooldown(1, 3.0)
    async def reset(self, interaction: discord.Interaction) -> None:
        if interaction.channel_id in self.chat_sessions:
            self.chat_sessions[interaction.channel_id].clear()
        await interaction.response.send_message(
            "🧹 **AI conversation memory has been cleared for this channel.**",
            ephemeral=True,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return

        db = await self._get_db()
        if not db:
            return

        # ==========================================
        # 1. DIRECT MESSAGE (DM) AGENTIC AI CHAT
        # ==========================================
        if not message.guild:
            if not message.content and not message.attachments:
                return

            if message.content and "--ignore" in message.content.lower():
                return

            usage_info = await db.get_daily_token_usage(message.author.id)
            if usage_info["tokens_used"] >= usage_info["max_limit"]:
                limit_view = build_limit_view(usage_info)
                await message.channel.send(view=limit_view)
                return

            user_memory = await db.get_user_memory(message.author.id)
            system_instruction = await build_dynamic_system_prompt(
                db=db,
                guild=None,
                user=message.author,
                user_memory=user_memory,
            )

            history = list(self.chat_sessions[message.channel.id])
            images = await extract_message_images(message)
            audio_text = await extract_message_audio_transcription(message)

            msg_ts = message.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            raw_prompt = message.content or ""
            if audio_text:
                confirm_view = AIConfirmationView(author_id=message.author.id, audio_text=audio_text, timeout=120.0)
                confirm_msg = await message.channel.send(view=confirm_view)

                await confirm_view.wait()

                if not confirm_view.confirmed:
                    return

                # Explicitly mention to AI that the message was audio
                user_prompt = (
                    f"[{msg_ts}] {message.author.display_name} (ID: {message.author.id}) [Spoke via Audio/Voice Message]:\n"
                    f"\"{audio_text}\""
                )
                if raw_prompt:
                    user_prompt += f"\n\n[Accompanying Text Typed by User]: {raw_prompt}"
            else:
                user_prompt = f"[{msg_ts}] {message.author.display_name} (ID: {message.author.id}): {raw_prompt or ('Please inspect this image.' if images else '')}"

            if not user_prompt and not images:
                return

            ctx = ToolContext(
                bot=self.bot,
                guild=None,
                channel=message.channel,
                author=message.author,
                message=message,
                db=db,
            )

            dm_agent_steps: Dict[str, List[str]] = defaultdict(list)
            dm_progress_msg: Optional[discord.Message] = None

            async def _send_or_edit_dm_progress(embs: List[discord.Embed]):
                nonlocal dm_progress_msg
                if dm_progress_msg is None:
                    dm_progress_msg = await message.channel.send(embeds=embs)
                else:
                    await dm_progress_msg.edit(embeds=embs)

            dm_streamer = ThrottledEmbedStreamer(_send_or_edit_dm_progress)

            async def on_dm_progress(event: Union[Dict[str, Any], str]):
                if isinstance(event, dict):
                    subagent_id = event.get("subagent_id", "general")
                    line = event.get("line", str(event))
                    dm_agent_steps[subagent_id].append(line)
                else:
                    dm_agent_steps["general"].append(str(event))
                prog_embeds = build_agent_embeds(dm_agent_steps, finished=False)
                await dm_streamer.push(prog_embeds)

            start_time = time.perf_counter()
            async with message.channel.typing():
                response_text, tokens, updated_contents = await self.agent.run(
                    ctx=ctx,
                    user_prompt=user_prompt,
                    system_instruction=system_instruction,
                    chat_history=list(history),
                    images=images if images else None,
                    status_callback=on_dm_progress,
                )
                if updated_contents:
                    self.chat_sessions[message.channel.id] = deque(updated_contents, maxlen=20)
                latency_ms = (time.perf_counter() - start_time) * 1000

                if dm_agent_steps:
                    final_prog_embeds = build_agent_embeds(dm_agent_steps, finished=True)
                    await dm_streamer.flush(final_prog_embeds)

                new_total = usage_info["tokens_used"]
                if tokens > 0:
                    new_total = await db.add_token_usage(message.author.id, tokens)

                dm_embeds_to_send: List[discord.Embed] = []
                if getattr(ctx, "staged_actions", None):
                    dm_embeds_to_send.append(build_staged_actions_embed(ctx))

                generated_images = ctx.extra.get("generated_images", [])
                image_files: List[discord.File] = []
                image_embeds: List[discord.Embed] = []
                for i, img in enumerate(generated_images):
                    if img.get("bytes"):
                        filename = f"dexel_image_{i+1}.jpg"
                        image_files.append(discord.File(io.BytesIO(img["bytes"]), filename=filename))
                        image_embeds.append(build_image_attachment_embed(img, filename))

                if image_embeds:
                    dm_embeds_to_send.extend(image_embeds)

                sanitized_response = sanitize_ai_output(response_text)
                chunks = split_discord_message(sanitized_response, max_chars=1900) if sanitized_response.strip() else [""]
                for idx, chunk in enumerate(chunks):
                    is_last = (idx == len(chunks) - 1)
                    view_to_attach = ctx.attached_view if (is_last and ctx.attached_view) else discord.utils.MISSING
                    embeds_to_attach = dm_embeds_to_send if (is_last and dm_embeds_to_send) else []

                    send_kwargs = {
                        "content": chunk if chunk else None,
                        "allowed_mentions": discord.AllowedMentions.none(),
                    }
                    if embeds_to_attach:
                        send_kwargs["embeds"] = embeds_to_attach
                    if view_to_attach is not discord.utils.MISSING:
                        send_kwargs["view"] = view_to_attach
                    if is_last and image_files:
                        send_kwargs["files"] = image_files

                    sent = await message.channel.send(**send_kwargs)
                    if is_last and ctx.attached_view and hasattr(ctx.attached_view, "message"):
                        ctx.attached_view.message = sent



                asyncio.create_task(
                    ResponseLogger.log_ai_response(
                        self.bot,
                        user=message.author,
                        channel=message.channel,
                        guild=message.guild,
                        prompt_text=message.content,
                        response_text=response_text,
                        execution_time_ms=latency_ms,
                    )
                )

                if usage_info["tokens_used"] < 0.8 * usage_info["max_limit"] and new_total >= 0.8 * usage_info["max_limit"]:
                    warn_view = build_warning_view(usage_info["max_limit"], new_total)
                    await message.channel.send(view=warn_view)
            return

        # ==========================================
        # 2. SERVER AI CHANNEL AGENTIC CHAT
        # ==========================================
        config_row = await db.get_ai_config(message.guild.id)
        if not config_row or not config_row["channel_id"] or message.channel.id != config_row["channel_id"]:
            return

        if message.content and "--ignore" in message.content.lower():
            return

        # Check if there is an active Implementation Plan awaiting review in this channel
        active_plan = self.active_plans.get(message.channel.id)
        if active_plan and active_plan.status == "pending_review" and message.author.id == active_plan.author_id:
            ctx = ToolContext(
                bot=self.bot,
                guild=message.guild,
                channel=message.channel,
                author=message.author,
                message=message,
                db=db,
            )
            await self.handle_plan_comment(active_plan, message.content, ctx, None)
            return

        usage_info = await db.get_daily_token_usage(message.author.id)
        if usage_info["tokens_used"] >= usage_info["max_limit"]:
            limit_view = build_limit_view(usage_info)
            await message.channel.send(view=limit_view, reference=message)
            return

        user_key = (message.guild.id, message.author.id)

        if message.author.id not in self.memory_cache:
            self.memory_cache[message.author.id] = await db.get_user_memory(message.author.id)

        user_memory = self.memory_cache[message.author.id]

        # Inactivity and background memory tracking
        self.user_pending[user_key].append(f"[User] {message.author.display_name}: {message.content}")
        self.user_counter[user_key] += 1

        existing_task = self.inactivity_tasks.pop(user_key, None)
        if existing_task and not existing_task.done():
            existing_task.cancel()
        self.inactivity_tasks[user_key] = asyncio.create_task(
            self._inactivity_timer(user_key, message.author.id)
        )

        pre_prompt = config_row.get("pre_prompt", "")
        persona = config_row.get("persona", "butler")
        vision_enabled = config_row.get("vision_enabled", True)
        audio_enabled = config_row.get("audio_enabled", True)

        disabled_categories = []
        if not config_row.get("tools_web_search", True):
            disabled_categories.extend(["external", "research"])
        if not config_row.get("tools_admin", True):
            disabled_categories.extend(["admin", "server_admin"])
        if not config_row.get("tools_moderation", True):
            disabled_categories.append("moderation")

        author_member = message.author
        if message.guild and not isinstance(author_member, discord.Member) and hasattr(message.guild, "get_member"):
            author_member = message.guild.get_member(message.author.id) or author_member

        system_instruction = await build_dynamic_system_prompt(
            db=db,
            guild=message.guild,
            user=author_member,
            pre_prompt=pre_prompt,
            persona=persona,
            user_memory=user_memory,
        )

        history = list(self.chat_sessions[message.channel.id])
        images = await extract_message_images(message) if vision_enabled else []
        audio_text = await extract_message_audio_transcription(message) if audio_enabled else None

        raw_content = message.content or ""
        if audio_text:
            confirm_view = AIConfirmationView(author_id=message.author.id, audio_text=audio_text, timeout=120.0)
            confirm_msg = await message.channel.send(view=confirm_view, reference=message)

            await confirm_view.wait()

            if not confirm_view.confirmed:
                return

            msg_ts = message.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            prompt_body = (
                f"[Audio/Voice Message]: \"{audio_text}\""
            )
            if raw_content:
                prompt_body += f"\n[Accompanying Text]: {raw_content}"
            user_prompt = f"[{msg_ts}] {message.author.display_name} (ID: {message.author.id}) [Spoke via Audio/Voice Message]:\n{prompt_body}"
        else:
            msg_ts = message.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            user_prompt = f"[{msg_ts}] {message.author.display_name} (ID: {message.author.id}): {raw_content or ('Please inspect this image.' if images else '')}"

        ctx = ToolContext(
            bot=self.bot,
            guild=message.guild,
            channel=message.channel,
            author=author_member,
            message=message,
            db=db,
        )

        ch_agent_steps: Dict[str, List[str]] = defaultdict(list)
        ch_progress_msg: Optional[discord.Message] = None

        async def _send_or_edit_ch_progress(embs: List[discord.Embed]):
            nonlocal ch_progress_msg
            if ch_progress_msg is None:
                ch_progress_msg = await message.channel.send(embeds=embs, reference=message)
            else:
                await ch_progress_msg.edit(embeds=embs)

        ch_streamer = ThrottledEmbedStreamer(_send_or_edit_ch_progress)

        async def on_channel_progress(event: Union[Dict[str, Any], str]):
            if isinstance(event, dict):
                subagent_id = event.get("subagent_id", "general")
                line = event.get("line", str(event))
                ch_agent_steps[subagent_id].append(line)
            else:
                ch_agent_steps["general"].append(str(event))
            prog_embeds = build_agent_embeds(ch_agent_steps, finished=False)
            await ch_streamer.push(prog_embeds)

        start_time = time.perf_counter()
        async with message.channel.typing():
            response_text, tokens, updated_contents = await self.agent.run(
                ctx=ctx,
                user_prompt=user_prompt,
                system_instruction=system_instruction,
                chat_history=list(history),
                images=images if images else None,
                disabled_categories=disabled_categories if disabled_categories else None,
                status_callback=on_channel_progress,
            )
            if updated_contents:
                self.chat_sessions[message.channel.id] = deque(updated_contents, maxlen=20)
            latency_ms = (time.perf_counter() - start_time) * 1000

            if ch_agent_steps:
                final_prog_embeds = build_agent_embeds(ch_agent_steps, finished=True)
                await ch_streamer.flush(final_prog_embeds)

            new_total = usage_info["tokens_used"]
            if tokens > 0:
                new_total = await db.add_token_usage(message.author.id, tokens)

            ch_embeds_to_send: List[discord.Embed] = []
            proposed_plan: Optional[PlanState] = ctx.extra.get("proposed_plan")
            plan_file: Optional[discord.File] = None
            if proposed_plan:
                self.active_plans[message.channel.id] = proposed_plan
                p_embed, plan_file = build_plan_embed_and_file(proposed_plan, message.author.display_name)
                ch_embeds_to_send.append(p_embed)

            if getattr(ctx, "staged_actions", None):
                ch_embeds_to_send.append(build_staged_actions_embed(ctx))

            generated_images = ctx.extra.get("generated_images", [])
            image_files: List[discord.File] = []
            image_embeds: List[discord.Embed] = []
            for i, img in enumerate(generated_images):
                if img.get("bytes"):
                    filename = f"dexel_image_{i+1}.jpg"
                    image_files.append(discord.File(io.BytesIO(img["bytes"]), filename=filename))
                    image_embeds.append(build_image_attachment_embed(img, filename))

            if image_embeds:
                ch_embeds_to_send.extend(image_embeds)

            sanitized_response = sanitize_ai_output(response_text)
            chunks = split_discord_message(sanitized_response, max_chars=1900) if sanitized_response.strip() else [""]
            for idx, chunk in enumerate(chunks):
                is_last = (idx == len(chunks) - 1)
                view_to_attach = ctx.attached_view if (is_last and ctx.attached_view) else discord.utils.MISSING
                embeds_to_attach = ch_embeds_to_send if (is_last and ch_embeds_to_send) else []

                send_kwargs = {
                    "content": chunk if chunk else None,
                    "reference": message if idx == 0 else None,
                    "allowed_mentions": discord.AllowedMentions.none(),
                }
                if embeds_to_attach:
                    send_kwargs["embeds"] = embeds_to_attach
                if view_to_attach is not discord.utils.MISSING:
                    send_kwargs["view"] = view_to_attach
                if is_last and plan_file:
                    send_kwargs["file"] = plan_file
                elif is_last and image_files:
                    send_kwargs["files"] = image_files

                sent = await message.channel.send(**send_kwargs)
                if is_last and ctx.attached_view and hasattr(ctx.attached_view, "message"):
                    ctx.attached_view.message = sent



            asyncio.create_task(
                ResponseLogger.log_ai_response(
                    self.bot,
                    user=message.author,
                    channel=message.channel,
                    guild=message.guild,
                    prompt_text=message.content,
                    response_text=response_text,
                    execution_time_ms=latency_ms,
                )
            )

            if usage_info["tokens_used"] < 0.8 * usage_info["max_limit"] and new_total >= 0.8 * usage_info["max_limit"]:
                warn_view = build_warning_view(usage_info["max_limit"], new_total)
                await message.channel.send(view=warn_view, reference=sent)

        self.user_pending[user_key].append(f"[Assistant] {response_text}")
        self.user_counter[user_key] += 1

        if self.user_counter[user_key] >= MEMORY_TRIGGER:
            asyncio.create_task(self._trigger_memory_update(user_key, message.author.id))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AIChat(bot))