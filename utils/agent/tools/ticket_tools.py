import json
import logging
from typing import Dict, Any, Optional, List
import discord

from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.llm import LLMHelper, cosine_similarity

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
    """Calls human staff into the ticket (the Tickets cog pings the staff role in a card and pauses the AI)."""
    cog = ctx.bot.get_cog("ticket") if ctx.bot else None
    if not ctx.guild or cog is None:
        return {"error": "This tool only works inside a ticket."}
    summary_text = reason.strip() if reason else "The member asked for help from staff."
    ok, text = await cog.call_staff(ctx.channel, ctx.author, summary=summary_text)
    if not ok:
        return {"error": text}
    ctx.extra["staff_called"] = True
    return {
        "status": "success",
        "action": "call_staff",
        "executive_summary": summary_text,
        "message": "Staff were notified with the summary and AI replies are paused for this ticket.",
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
    """Stages closing the current ticket; the Tickets cog checks who may close it when Execute is pressed."""
    cog = ctx.bot.get_cog("ticket") if ctx.bot else None
    if not ctx.guild or cog is None:
        return {"error": "This tool only works inside a ticket."}
    ticket, _cfg = await cog.get_open_ticket(ctx.channel)
    if ticket is None:
        return {"error": "This channel is not an open ticket."}

    async def _execute_close():
        ok, text = await cog.close_ticket(ctx.channel, ctx.author, reason=reason)
        if ok:
            ctx.extra["ticket_closed"] = True
        return text

    ctx.staged_actions.append({
        "name": "close_ticket",
        "action_type": "🎫 Close Support Ticket",
        "target_name": f"#{ctx.channel.name}",
        "target_id": ctx.channel.id,
        "reason": reason or "User requested ticket closure",
        "description": f"Close ticket #{ctx.channel.name}",
        "impact_details": "Closes the ticket and posts the summary and transcript.",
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
        "ticket_commands": "Admins set up tickets with `/ticket setup`. Members and staff close a ticket with `/ticket close` or the Close button.",
        "ai_features": "Use `/ai chat` for direct AI help, `/ai usage` to check the daily AI usage, and `/ai config` for AI settings and your own API keys.",
        "moderation_commands": "Moderation commands include `/warn`, `/timeout`, `/kick`, `/ban`, `/nuke`, `/slowmode`, `/dehoist`, `/autolog`, `/modlogs`.",
        "music_and_games": "Stream music with `/play`, `/queue`, `/skip` and `/music`. Server games include `/counting`.",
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
    """Returns metadata for the current ticket."""
    if not ctx.guild or not ctx.db:
        return {"error": "This tool only works inside a ticket."}
    try:
        ticket = await ctx.db.get_ticket_by_channel(ctx.channel.id)
        if not ticket:
            return {"error": "This channel is not a ticket."}
        cfg = await ctx.db.get_module_config("tickets", ctx.guild.id)
        return {
            "status": "success",
            "ticket_channel_id": str(ctx.channel.id),
            "creator_user_id": str(ticket["user_id"]),
            "ticket_status": ticket["status"],
            "topic": ticket.get("topic"),
            "claimed_by": str(ticket["claimed_by"]) if ticket.get("claimed_by") else None,
            "ai_active": ticket["ai_active"],
            "created_at": str(ticket["created_at"]),
            "staff_role_id": str(cfg["staff_role_id"]) if cfg.get("staff_role_id") else None,
        }
    except Exception as e:
        logger.error(f"[ticket_tools.get_ticket_info] Error fetching ticket info: {e}")
        return {"error": "Couldn't read this ticket right now."}
