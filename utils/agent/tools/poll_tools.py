import datetime
from typing import Dict, Any, List, Optional, Union
import discord
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.agent.tools.discord_tools import caller_cannot_read
from utils.agent.tools.moderation_tools import BatchActionPlanView


@registry.register(
    name="create_channel_poll",
    description=(
        "Create a native Discord poll in a text, announcement, or thread channel. "
        "Supports 1 to 10 answers with optional emojis, single/multi-choice selection, and duration in hours (1, 4, 8, 24, 72, 168). "
        "Stages creation into Action Plan."
    ),
    parameters={
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "The poll question or topic (max 300 characters)."},
            "answers": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of 2 to 10 answer options (e.g. ['Option A', 'Option B', 'Option C']).",
            },
            "duration_hours": {
                "type": "integer",
                "description": "Duration of the poll in hours (default 24). Valid values: 1, 4, 8, 24, 72, 168.",
            },
            "multiple_answers": {
                "type": "boolean",
                "description": "Whether users can select multiple answers (default false).",
            },
            "channel_id": {
                "type": "integer",
                "description": "Optional channel ID to send the poll in. If omitted, uses current channel.",
            },
            "reason": {"type": "string", "description": "Audit log or tracking reason for creating the poll."},
        },
        "required": ["question", "answers"],
    },
    category="discord",
    subagent="community",
)
async def create_channel_poll(
    ctx: ToolContext,
    question: str,
    answers: List[str],
    duration_hours: int = 24,
    multiple_answers: bool = False,
    channel_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Polls can only be created inside a Discord server channel."}

    if not hasattr(discord, "Poll"):
        return {"error": "Native polls are not supported by the current discord.py runtime version."}

    target_channel_id = channel_id or ctx.channel_id
    channel = ctx.guild.get_channel(target_channel_id)
    denied = caller_cannot_read(ctx, channel)
    if denied:
        return {"error": denied}
    if not channel or not hasattr(channel, "send"):
        return {"error": f"Channel with ID {target_channel_id} was not found or is not a text-based channel."}

    me = ctx.guild.me
    if not channel.permissions_for(me).send_messages:
        return {"error": "Dexel lacks permission to send messages in this channel."}
    if isinstance(ctx.author, discord.Member) and not channel.permissions_for(ctx.author).send_messages:
        return {"error": "You can't send messages in that channel, so I can't post a poll there for you."}

    clean_question = question.strip()[:300]
    if not clean_question:
        return {"error": "Poll question cannot be empty."}

    cleaned_answers = [a.strip() for a in answers if a and a.strip()]
    if len(cleaned_answers) < 1 or len(cleaned_answers) > 10:
        return {"error": "A poll must have between 1 and 10 answer options."}

    valid_durations = [1, 4, 8, 24, 72, 168]
    dur = duration_hours if duration_hours in valid_durations else 24

    async def _execute_create_poll():
        poll = discord.Poll(
            question=clean_question,
            duration=datetime.timedelta(hours=dur),
            multiple=multiple_answers,
        )
        for ans_text in cleaned_answers:
            poll.add_answer(text=ans_text[:55])

        msg = await channel.send(poll=poll)
        return (
            f"Created native poll **'{clean_question}'** in <#{channel.id}> "
            f"([Message ID {msg.id}]({msg.jump_url})) with {len(cleaned_answers)} options [Duration: {dur}h]."
        )

    ctx.staged_actions.append({
        "name": "create_channel_poll",
        "action_type": "📊 Create Channel Poll",
        "target_name": f"#{channel.name}",
        "target_id": str(channel.id),
        "reason": reason or "Poll creation requested",
        "description": f"Create poll '{clean_question[:50]}' in #{channel.name}",
        "impact_details": (
            f"Question: {clean_question}\n"
            f"Options: {', '.join(cleaned_answers)}\n"
            f"Duration: {dur}h | Multiple: {multiple_answers}"
        ),
        "hierarchy_check": "Passed",
        "func": _execute_create_poll,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_channel_poll",
        "question": clean_question,
        "channel": channel.name,
        "options_count": len(cleaned_answers),
        "duration_hours": dur,
        "instruction": f"Creation of poll '{clean_question}' in #{channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="end_channel_poll",
    description="Prematurely end an ongoing native Discord poll before its scheduled duration finishes. Requires 'manage_messages' permission. Stages end action into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The message ID of the poll message."},
            "channel_id": {"type": "integer", "description": "Channel ID containing the poll. If omitted, uses current channel."},
            "reason": {"type": "string", "description": "Audit log or tracking reason for ending the poll."},
        },
        "required": ["message_id"],
    },
    required_perm="manage_messages",
    category="admin",
    subagent="server_admin",
)
async def end_channel_poll(
    ctx: ToolContext,
    message_id: int,
    channel_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Polls can only be managed inside a server."}

    target_channel_id = channel_id or ctx.channel_id
    channel = ctx.guild.get_channel(target_channel_id)
    denied = caller_cannot_read(ctx, channel)
    if denied:
        return {"error": denied}
    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel with ID {target_channel_id} was not found."}

    try:
        msg = await channel.fetch_message(message_id)
    except Exception as e:
        return {"error": f"Could not fetch message {message_id}: {str(e)}"}

    if not getattr(msg, "poll", None):
        return {"error": f"Message {message_id} does not contain an active native poll."}

    if getattr(msg.poll, "is_finalised", lambda: False)():
        return {"error": f"The poll on message {message_id} has already ended/finalised."}

    async def _execute_end_poll():
        await msg.poll.end()
        return f"Ended poll **'{msg.poll.question.text}'** on message `{msg.id}` in <#{channel.id}>."

    ctx.staged_actions.append({
        "name": "end_channel_poll",
        "action_type": "⏹️ End Channel Poll",
        "target_name": f"Poll {msg.id}",
        "target_id": str(msg.id),
        "reason": reason or "Premature poll closure requested",
        "description": f"End poll '{msg.poll.question.text}' in #{channel.name}",
        "impact_details": f"Poll Question: {msg.poll.question.text}, Options: {len(msg.poll.answers)}.",
        "hierarchy_check": "Passed",
        "func": _execute_end_poll,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "end_channel_poll",
        "message_id": msg.id,
        "question": msg.poll.question.text,
        "instruction": f"Ending poll '{msg.poll.question.text}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="get_poll_details",
    description="Retrieve full details, voter breakdown, answer vote counts, and finalization status of a native Discord poll.",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The message ID of the poll message."},
            "channel_id": {"type": "integer", "description": "Channel ID containing the poll. If omitted, uses current channel."},
        },
        "required": ["message_id"],
    },
    category="discord",
    subagent="community",
)
async def get_poll_details(
    ctx: ToolContext,
    message_id: int,
    channel_id: Optional[int] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Polls can only be inspected inside a server."}

    target_channel_id = channel_id or ctx.channel_id
    channel = ctx.guild.get_channel(target_channel_id)
    denied = caller_cannot_read(ctx, channel)
    if denied:
        return {"error": denied}
    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel with ID {target_channel_id} was not found."}

    try:
        msg = await channel.fetch_message(message_id)
    except Exception as e:
        return {"error": f"Failed to retrieve message {message_id}: {str(e)}"}

    poll = getattr(msg, "poll", None)
    if not poll:
        return {"error": f"Message {message_id} does not contain a native poll."}

    answers_data = []
    total_votes = 0
    for idx, ans in enumerate(poll.answers, 1):
        v_count = getattr(ans, "vote_count", 0)
        total_votes += v_count
        emoji_str = str(ans.emoji) if getattr(ans, "emoji", None) else None
        answers_data.append({
            "answer_id": getattr(ans, "id", idx),
            "text": getattr(ans, "text", ""),
            "emoji": emoji_str,
            "vote_count": v_count,
        })

    is_final = poll.is_finalised() if callable(getattr(poll, "is_finalised", None)) else getattr(poll, "is_finalised", False)

    return {
        "message_id": msg.id,
        "channel_name": channel.name,
        "question": poll.question.text if hasattr(poll.question, "text") else str(poll.question),
        "is_finalised": is_final,
        "multiple_allowed": getattr(poll, "multiple", False),
        "duration_hours": getattr(poll.duration, "total_seconds", lambda: 0)() // 3600 if getattr(poll, "duration", None) else None,
        "total_votes": total_votes,
        "answers": answers_data,
        "jump_url": msg.jump_url,
    }
