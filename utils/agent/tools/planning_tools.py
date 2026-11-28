import io
import inspect
import asyncio
import datetime
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional
import discord
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.ui import COLOR_DEFAULT


@dataclass
class PlanState:
    guild_id: Optional[int]
    channel_id: int
    author_id: int
    title: str
    summary: str
    markdown_content: str
    phases: List[Dict[str, Any]] = field(default_factory=list)
    completed_actions: List[str] = field(default_factory=list)
    created_entities: Dict[str, List[int]] = field(default_factory=dict)
    rollback_actions: List[Dict[str, Any]] = field(default_factory=list)
    current_phase: int = 1
    total_phases: int = 1
    status: str = "pending_review"  # pending_review, in_progress, completed, cancelled
    message_id: Optional[int] = None
    original_prompt: str = ""


def build_plan_embed_and_file(plan: PlanState, author_name: str) -> tuple[discord.Embed, discord.File]:
    """Constructs a Discord Embed and an attached .md file for the Implementation Plan."""
    title_text = f"Implementation Plan: {plan.title}"[:250]
    summary_text = (plan.summary or "A comprehensive multi-phase plan has been drafted for your review.")[:2000]
    embed = discord.Embed(
        title=title_text,
        description=summary_text,
        color=COLOR_DEFAULT,
    )

    MAX_PLAN_EMBED_CHARS = 4800
    MAX_PHASE_FIELDS = 12

    if plan.phases:
        for idx, phase in enumerate(plan.phases, start=1):
            phase_name = str(phase.get("name", f"Phase {idx}"))[:80]
            phase_desc = str(phase.get("description", "Details in attached plan."))[:150]
            items = phase.get("items", [])
            items_text = "\n".join(f"• {str(it)[:100]}" for it in items[:4]) if items else phase_desc
            if len(items) > 4:
                items_text += f"\n• *(+{len(items) - 4} more items)*"

            field_name = f"Phase {idx}: {phase_name}"[:250]
            field_value = items_text[:1000]

            projected_len = len(embed) + len(field_name) + len(field_value) + 200
            if len(embed.fields) >= MAX_PHASE_FIELDS or projected_len > MAX_PLAN_EMBED_CHARS:
                remaining = len(plan.phases) - idx + 1
                embed.add_field(
                    name="Additional Phases",
                    value=f"• *(+{remaining} additional phases detailed in attached file)*",
                    inline=False,
                )
                break

            embed.add_field(name=field_name, value=field_value, inline=False)

    status_str = {
        "pending_review": "⏳ Pending User Review & Approval",
        "in_progress": f"⚡ In Progress (Phase {plan.current_phase}/{plan.total_phases})",
        "completed": "✅ Completed End-to-End",
        "cancelled": "🛑 Cancelled",
    }.get(plan.status, plan.status)

    embed.add_field(name="Plan Status", value=str(status_str)[:100], inline=True)
    embed.set_footer(text=f"Requested by {author_name[:50]} • Click Approve to begin execution or Comment to adjust"[:2000])

    # Generate .md attachment
    file_bytes = plan.markdown_content.encode("utf-8")
    md_file = discord.File(io.BytesIO(file_bytes), filename="implementation_plan.md")
    return embed, md_file


@registry.register(
    name="propose_implementation_plan",
    description=(
        "Propose a comprehensive, multi-phase Implementation Plan (with a full markdown document) "
        "for complex server setups, channel reorganizations, role hierarchies, or multi-step administrative overhauls. "
        "Must be called BEFORE staging destructive or multi-stage actions when the user asks for an end-to-end setup. "
        "Always bundle as many simultaneous independent actions into each phase as possible, and only create separate phases for actions that strictly depend on prior phases."
    ),
    parameters={
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Brief title of the implementation plan (e.g. 'Gaming Server End-to-End Setup')."},
            "summary": {"type": "string", "description": "High-level summary of what the plan accomplishes."},
            "markdown_content": {
                "type": "string",
                "description": "The complete, detailed implementation plan formatted in Markdown (including goal, phases breakdown, list of categories, channels, roles with permissions, and verification steps).",
            },
            "phases": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "phase_number": {"type": "integer"},
                        "name": {"type": "string", "description": "Phase title (e.g. 'Base Categories & Roles')"},
                        "description": {"type": "string", "description": "Brief phase description"},
                        "items": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "List of ALL simultaneous actions/items in this phase. Must include all independent actions that can be executed concurrently in this phase (e.g. ['Create category GAMING HUB', 'Create category COMMUNITY', 'Create role Gamer', 'Create role VIP']).",
                        },
                    },
                    "required": ["phase_number", "name"],
                },
                "description": "List of structured execution phases. Each phase MUST bundle as many simultaneous independent actions as possible. Only separate phases when actions have strict dependencies on prior phases.",
            },
        },
        "required": ["title", "summary", "markdown_content"],
    },
    category="admin",
    subagent="server_admin",
)
async def propose_implementation_plan(
    ctx: ToolContext,
    title: str,
    summary: str,
    markdown_content: str,
    phases: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    phases_list = phases or []
    total_phases = len(phases_list) if phases_list else 1

    plan_state = PlanState(
        guild_id=ctx.guild_id,
        channel_id=ctx.channel_id,
        author_id=ctx.author_id,
        title=title.strip(),
        summary=summary.strip(),
        markdown_content=markdown_content.strip(),
        phases=phases_list,
        current_phase=1,
        total_phases=total_phases,
        status="pending_review",
        original_prompt=getattr(ctx.message, "content", ""),
    )

    ctx.extra["proposed_plan"] = plan_state

    from utils.agent.tools.moderation_tools import ImplementationPlanView
    ctx.attached_view = ImplementationPlanView(ctx, plan_state)

    return {
        "status": "plan_proposed",
        "title": title,
        "total_phases": total_phases,
        "instruction": (
            f"Implementation plan '{title}' has been drafted and attached with a full .md document. "
            f"Present the plan overview to the user and inform them they can click 'Approve Plan' to begin execution, "
            f"or 'Add Comment' (or type in chat) to request any adjustments."
        ),
    }


@registry.register(
    name="rollback_last_action_plan",
    description="Roll back / revert the most recent batch of staged administrative or moderation actions executed in this channel.",
    parameters={
        "type": "object",
        "properties": {
            "reason": {"type": "string", "description": "Optional reason for reverting the actions."}
        },
    },
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def rollback_last_action_plan(ctx: ToolContext, reason: Optional[str] = None) -> Dict[str, Any]:
    """Autonomous rollback tool allowing the agent to cleanly undo recent staged changes."""
    from utils.agent.tools.moderation_tools import (
        BatchActionPlanView, RECENT_ROLLBACK_STACKS, take_rollback_stack,
    )

    perms = getattr(ctx.author, "guild_permissions", None)
    is_admin = bool(perms and perms.administrator) or (ctx.guild is not None and ctx.author_id == ctx.guild.owner_id)
    rollback_items = take_rollback_stack(ctx.channel_id, ctx.author_id, is_admin)
    if not rollback_items:
        return {
            "status": "no_actions_to_rollback",
            "message": "No action plan you executed here in the last 15 minutes can be undone.",
            "recovery_hint": "Only the member who executed a plan (or an Administrator) can undo it, within 15 minutes.",
        }

    async def _execute_rollback():
        revert_log = []
        for item in reversed(rollback_items):
            try:
                r_func = item.get("rollback_func")
                if callable(r_func):
                    res = r_func()
                    if inspect.iscoroutine(res) or asyncio.iscoroutine(res):
                        await res
                    revert_log.append(f"Reverted: {item.get('description', 'Action')}")
                elif item.get("entity_type") == "channel" and ctx.guild:
                    ch = ctx.guild.get_channel(item.get("entity_id"))
                    if ch:
                        await ch.delete(reason=f"Action plan rollback: {reason or 'Requested by user'}")
                        revert_log.append(f"Deleted channel #{item.get('entity_name', 'channel')}")
                elif item.get("entity_type") == "role" and ctx.guild:
                    r = ctx.guild.get_role(item.get("entity_id"))
                    if r:
                        await r.delete(reason=f"Action plan rollback: {reason or 'Requested by user'}")
                        revert_log.append(f"Deleted role @{item.get('entity_name', 'role')}")
            except Exception as e:
                revert_log.append(f"Failed to revert {item.get('description', 'action')}: {str(e)[:200]}")
        RECENT_ROLLBACK_STACKS.pop(ctx.channel_id, None)
        return "; ".join(revert_log) or "Nothing to undo."

    ctx.staged_actions.append({
        "name": "rollback_last_action_plan",
        "action_type": "↩️ Undo Last Action Plan",
        "target_name": f"{len(rollback_items)} change(s)",
        "target_id": "Rollback",
        "required_perm": "manage_guild",
        "reason": reason or "Undo the last executed plan",
        "description": "Undo the last executed action plan",
        "impact_details": "; ".join(str(i.get("description", "Action")) for i in rollback_items)[:900],
        "hierarchy_check": "Passed",
        "func": _execute_rollback,
    })
    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()
    return {
        "status": "staged_pending_user_confirmation",
        "action": "rollback_last_action_plan",
        "instruction": "Undoing the last plan is staged. Ask the member to press Execute to confirm.",
    }
