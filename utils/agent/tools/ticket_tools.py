import asyncio
import json
import logging
import datetime
from typing import Dict, Any, Optional, List
import discord

from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.llm import LLMHelper, cosine_similarity
from utils.ui import COLOR_DEFAULT

logger = logging.getLogger("dexel.agent.ticket_tools")


@registry.register(
    name="call_staff",
    description="Escalate the support ticket and call human staff when the user asks for human staff/admin assistance, or when an issue cannot be resolved by AI. You MUST provide a clear, concise 2-3 sentence executive summary in 'reason' describing the user's core problem, what troubleshooting was tried, and why staff is needed.",
    parameters={
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": "A concise 2-3 sentence executive summary of the user's issue, what was already checked or attempted, and what staff needs to assist with.",
            }
        },
        "required": ["reason"],
    },
    category="support",
    subagent="support",
)
async def call_staff(ctx: ToolContext, reason: Optional[str] = None) -> Dict[str, Any]:
    """Calls human staff into the ticket channel with an AI Executive Summary and pauses AI responses."""
    if not ctx.guild or not isinstance(ctx.channel, discord.TextChannel):
        return {"error": "This tool can only be executed within a server text channel."}

    ctx.extra["staff_called"] = True

    staff_role_mention = "@here"
    staff_role_name = "Staff"
    if ctx.db:
        try:
            cfg = await ctx.db.get_ticket_config(ctx.guild.id)
            if cfg and cfg.get("staff_role_id"):
                role = ctx.guild.get_role(cfg["staff_role_id"])
                if role:
                    staff_role_mention = role.mention
                    staff_role_name = role.name

            await ctx.db.update_ticket_ai_state(
                ctx.channel.id, ai_active=False, last_message_by="user"
            )
        except Exception as e:
            logger.error(f"[ticket_tools.call_staff] Error updating ticket state in DB: {e}")

    summary_text = reason.strip() if reason else "The user has requested human staff assistance for their inquiry."

    embed = discord.Embed(
        title="Human Staff Escalation",
        description=f"{ctx.author.mention} requested assistance from **{staff_role_name}**.",
        color=COLOR_DEFAULT,
    )
    embed.add_field(
        name="📋 AI Executive Summary",
        value=summary_text[:1024],
        inline=False,
    )
    embed.add_field(name="👤 User", value=f"{ctx.author.display_name} (`{ctx.author.id}`)", inline=True)
    embed.add_field(name="🎫 Channel", value=ctx.channel.mention, inline=True)
    embed.set_footer(text="Automated AI responses are now paused for this ticket.")

    try:
        await ctx.channel.send(content=f"{staff_role_mention} 🚨 **Staff Requested!**", embed=embed)
    except discord.HTTPException as e:
        logger.warning(f"[ticket_tools.call_staff] Failed to send staff ping: {e}")

    return {
        "status": "success",
        "action": "call_staff",
        "executive_summary": summary_text,
        "message": "Human staff have been notified with an executive summary and AI automated responses are now paused for this ticket.",
    }


from utils.agent.tools.moderation_tools import BatchActionPlanView


@registry.register(
    name="close_ticket",
    description="Close and finalize the current support ticket channel when the user explicitly requests to close or resolve their ticket. Stages the closure for confirmation.",
    parameters={
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": "The closing reason or summary of resolution.",
            }
        },
    },
    category="support",
    subagent="support",
)
async def close_ticket(ctx: ToolContext, reason: Optional[str] = None) -> Dict[str, Any]:
    """Initiates ticket closure, channel lock, and transcript generation via staged Action Plan."""
    if not ctx.guild or not isinstance(ctx.channel, discord.TextChannel):
        return {"error": "This tool can only be executed within a server ticket channel."}

    cog = ctx.bot.get_cog("Tickets") or ctx.bot.get_cog("ticket")
    if not cog or not hasattr(cog, "execute_ticket_close"):
        return {"error": "Tickets cog unavailable to execute close action."}

    async def _execute_close():
        ctx.extra["ticket_closed"] = True
        await cog.execute_ticket_close(ctx.channel, ctx.author)
        return f"Ticket #{ctx.channel.name} closed and transcript generated."

    ctx.staged_actions.append({
        "name": "close_ticket",
        "action_type": "🎫 Close Support Ticket",
        "target_name": f"#{ctx.channel.name}",
        "target_id": ctx.channel.id,
        "reason": reason or "User requested ticket closure",
        "description": f"Close ticket #{ctx.channel.name}",
        "impact_details": f"Locks ticket #{ctx.channel.name}, archives logs, and initiates ticket closure.",
        "hierarchy_check": "Passed",
        "func": _execute_close,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "close_ticket",
        "channel_name": ctx.channel.name,
        "instruction": f"Ticket closure for #{ctx.channel.name} is staged in the Action Plan. Click 'Execute' to finalize ticket close.",
    }


@registry.register(
    name="search_faq",
    description="Search server FAQ knowledge base (RAG semantic similarity), custom server rules/info, bot commands, and troubleshooting guidelines.",
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keywords or question describing what FAQ or server guidance to look up.",
            }
        },
        "required": ["query"],
    },
    category="support",
    subagent="support",
)
async def search_faq(ctx: ToolContext, query: str) -> Dict[str, Any]:
    """Looks up server custom information and performs RAG cosine similarity over server FAQs."""
    custom_server_info = ""
    matched_faqs: List[Dict[str, Any]] = []

    if ctx.db and ctx.guild:
        try:
            custom_server_info = await ctx.db.get_server_info_text(ctx.guild.id) or ""
            faqs = await ctx.db.get_ticket_faqs(ctx.guild.id)

            if faqs:
                llm = LLMHelper()
                query_emb = await llm.get_embedding(query)

                scored_faqs = []
                for f in faqs:
                    faq_emb = None
                    raw_emb = f.get("embedding")
                    if raw_emb:
                        try:
                            faq_emb = json.loads(raw_emb) if isinstance(raw_emb, str) else raw_emb
                        except Exception:
                            pass

                    score = 0.0
                    if query_emb and faq_emb:
                        score = cosine_similarity(query_emb, faq_emb)
                    else:
                        # Fallback text overlap heuristic
                        q_words = set(query.lower().split())
                        target_words = set((f["question"] + " " + f["answer"]).lower().split())
                        if target_words:
                            score = len(q_words & target_words) / len(q_words) if q_words else 0.0

                    scored_faqs.append({
                        "id": f["id"],
                        "question": f["question"],
                        "answer": f["answer"],
                        "relevance_score": round(score, 3),
                    })

                # Sort by score descending
                scored_faqs.sort(key=lambda x: x["relevance_score"], reverse=True)
                matched_faqs = scored_faqs[:3]
        except Exception as e:
            logger.error(f"[ticket_tools.search_faq] Error during FAQ RAG lookup: {e}")

    guidance = {
        "bot_overview": "Dexel is a multi-purpose Discord bot with autonomous ReAct AI, music streaming, tickets, moderation, and server utilities.",
        "ticket_commands": "Admins configure ticketing via `/ticket config`. Users/staff can close tickets via `/ticket close` or button.",
        "ai_features": "Use `/ai chat` for direct AI assistance, `/ai usage` to check daily token quotas, or `/ai keys` to configure custom API keys.",
        "moderation_commands": "Moderation commands include `/warn`, `/timeout`, `/kick`, `/ban`, `/nuke`, `/slowmode`, `/dehoist`, `/autolog`, `/modlogs`.",
        "music_and_games": "Stream music with `/play`, `/queue`, `/nowplaying`, `/skip`, `/volume`, `/loop`. Server games include `/counting`.",
    }

    return {
        "status": "success",
        "query": query,
        "matched_server_faqs": matched_faqs,
        "server_custom_info": custom_server_info if custom_server_info else "No custom server FAQ stored.",
        "general_guidance": guidance,
    }


@registry.register(
    name="get_ticket_info",
    description="Retrieve details about the current support ticket, including creator ID, creation timestamp, and server configuration.",
    parameters={
        "type": "object",
        "properties": {},
    },
    category="support",
    subagent="support",
)
async def get_ticket_info(ctx: ToolContext) -> Dict[str, Any]:
    """Returns metadata for the current ticket channel."""
    if not ctx.guild or not isinstance(ctx.channel, discord.TextChannel):
        return {"error": "Must be called within a server text channel."}

    if not ctx.db:
        return {"error": "Database manager unavailable."}

    try:
        ticket = await ctx.db.get_ticket_by_channel(ctx.channel.id)
        if not ticket:
            return {"error": "This channel is not registered as an active ticket in the database."}

        cfg = await ctx.db.get_ticket_config(ctx.guild.id)
        return {
            "status": "success",
            "ticket_channel_id": ctx.channel.id,
            "creator_user_id": ticket["user_id"],
            "ticket_status": ticket["status"],
            "ai_active": ticket["ai_active"],
            "created_at": str(ticket["created_at"]),
            "auto_close_seconds": cfg["auto_close_seconds"] if cfg else 300,
            "staff_role_id": cfg["staff_role_id"] if cfg else None,
        }
    except Exception as e:
        logger.error(f"[ticket_tools.get_ticket_info] Error fetching ticket info: {e}")
        return {"error": f"Failed to retrieve ticket info: {str(e)}"}
