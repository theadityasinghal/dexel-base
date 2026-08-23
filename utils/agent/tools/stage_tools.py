import re
from typing import Dict, Any, Optional, Union
import discord
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.agent.tools.moderation_tools import BatchActionPlanView


def resolve_stage_channel(
    guild: Optional[discord.Guild],
    channel_id_or_name: Union[int, str],
) -> Optional[discord.StageChannel]:
    """Resolves a StageChannel by ID, mention, or name."""
    if not guild or channel_id_or_name is None:
        return None

    if isinstance(channel_id_or_name, int):
        ch = guild.get_channel(channel_id_or_name)
        if isinstance(ch, discord.StageChannel):
            return ch
        return None

    s = str(channel_id_or_name).strip()
    clean_digits = re.sub(r"[<#>]", "", s)
    if clean_digits.isdigit():
        ch = guild.get_channel(int(clean_digits))
        if isinstance(ch, discord.StageChannel):
            return ch

    q_lower = s.lower().lstrip("#")
    for ch in guild.stage_channels:
        if ch.name.lower() == q_lower:
            return ch

    for ch in guild.stage_channels:
        if q_lower in ch.name.lower():
            return ch

    return None


@registry.register(
    name="create_stage_instance",
    description=(
        "Start/open a live Stage Instance in a Stage Channel with a specific topic and optional start notification. "
        "Requires 'manage_channels' and 'mute_members' permissions. Stages creation into Action Plan."
    ),
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The name, mention, or ID of the Stage Channel."},
            "topic": {"type": "string", "description": "The topic of the stage instance (1 to 120 characters)."},
            "send_start_notification": {
                "type": "boolean",
                "description": "Whether to notify @everyone when the stage starts (default false).",
            },
            "reason": {"type": "string", "description": "Audit log reason for opening the stage instance."},
        },
        "required": ["channel_id", "topic"],
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def create_stage_instance(
    ctx: ToolContext,
    channel_id: Union[int, str],
    topic: str,
    send_start_notification: bool = False,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Stage instances can only be created in a Discord server."}

    channel = resolve_stage_channel(ctx.guild, channel_id)
    if not channel:
        return {"error": f"Stage channel '{channel_id}' not found in this server."}

    me = ctx.guild.me
    if not channel.permissions_for(me).manage_channels:
        return {"error": f"Dexel lacks 'Manage Channels' permission in stage channel #{channel.name}."}

    # Check if a stage instance is already active
    existing_instance = getattr(channel, "instance", None) or getattr(channel, "stage_instance", None)
    if existing_instance:
        return {"error": f"A stage instance is already active in #{channel.name} with topic: '{existing_instance.topic}'."}

    clean_topic = topic.strip()[:120]
    if not clean_topic:
        return {"error": "Stage topic cannot be empty."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Stage opening requested'}"

    async def _execute_create_stage():
        instance = await channel.create_instance(
            topic=clean_topic,
            send_start_notification=send_start_notification,
            reason=mod_reason,
        )
        return f"Started Stage Instance **'{instance.topic}'** in <#{channel.id}> (Notify: {send_start_notification})."

    ctx.staged_actions.append({
        "name": "create_stage_instance",
        "action_type": "🎙️ Start Stage Instance",
        "target_name": f"#{channel.name}",
        "target_id": str(channel.id),
        "reason": reason or "Stage opening requested",
        "description": f"Start stage '{clean_topic}' in #{channel.name}",
        "impact_details": f"Channel: #{channel.name}, Topic: {clean_topic}, Notification: {send_start_notification}.",
        "hierarchy_check": "Passed",
        "func": _execute_create_stage,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_stage_instance",
        "channel_name": channel.name,
        "topic": clean_topic,
        "instruction": f"Starting stage '{clean_topic}' in #{channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="edit_stage_instance",
    description="Modify the topic of an active Stage Instance in a Stage Channel. Requires 'manage_channels' permission. Stages edit into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The name, mention, or ID of the Stage Channel."},
            "topic": {"type": "string", "description": "The new topic for the stage instance (1 to 120 characters)."},
            "reason": {"type": "string", "description": "Audit log reason for editing the stage instance."},
        },
        "required": ["channel_id", "topic"],
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def edit_stage_instance(
    ctx: ToolContext,
    channel_id: Union[int, str],
    topic: str,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Stage instances are server-only."}

    channel = resolve_stage_channel(ctx.guild, channel_id)
    if not channel:
        return {"error": f"Stage channel '{channel_id}' not found."}

    instance = getattr(channel, "instance", None) or getattr(channel, "stage_instance", None)
    if not instance:
        return {"error": f"No active stage instance found in #{channel.name} to edit."}

    clean_topic = topic.strip()[:120]
    if not clean_topic:
        return {"error": "New stage topic cannot be empty."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Stage topic edit requested'}"

    async def _execute_edit_stage():
        await instance.edit(topic=clean_topic, reason=mod_reason)
        return f"Updated stage topic in <#{channel.id}> to **'{clean_topic}'**."

    ctx.staged_actions.append({
        "name": "edit_stage_instance",
        "action_type": "🎙️ Edit Stage Instance",
        "target_name": f"#{channel.name}",
        "target_id": str(channel.id),
        "reason": reason or "Stage topic edit requested",
        "description": f"Change stage topic in #{channel.name} to '{clean_topic}'",
        "impact_details": f"Old Topic: {instance.topic} -> New Topic: {clean_topic}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_stage,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_stage_instance",
        "channel_name": channel.name,
        "new_topic": clean_topic,
        "instruction": f"Updating stage topic to '{clean_topic}' in #{channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="end_stage_instance",
    description="End and close the active Stage Instance in a Stage Channel. Requires 'manage_channels' permission. Stages closure into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The name, mention, or ID of the Stage Channel."},
            "reason": {"type": "string", "description": "Audit log reason for ending the stage instance."},
        },
        "required": ["channel_id"],
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def end_stage_instance(
    ctx: ToolContext,
    channel_id: Union[int, str],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Stage instances are server-only."}

    channel = resolve_stage_channel(ctx.guild, channel_id)
    if not channel:
        return {"error": f"Stage channel '{channel_id}' not found."}

    instance = getattr(channel, "instance", None) or getattr(channel, "stage_instance", None)
    if not instance:
        return {"error": f"No active stage instance found in #{channel.name} to end."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Stage closure requested'}"
    closed_topic = instance.topic

    async def _execute_end_stage():
        await instance.delete(reason=mod_reason)
        return f"Ended active stage instance **'{closed_topic}'** in <#{channel.id}>."

    ctx.staged_actions.append({
        "name": "end_stage_instance",
        "action_type": "🛑 End Stage Instance",
        "target_name": f"#{channel.name}",
        "target_id": str(channel.id),
        "reason": reason or "Stage closure requested",
        "description": f"End stage instance '{closed_topic}' in #{channel.name}",
        "impact_details": f"Closes live stage in #{channel.name} (Topic: {closed_topic}).",
        "hierarchy_check": "Passed",
        "func": _execute_end_stage,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "end_stage_instance",
        "channel_name": channel.name,
        "topic": closed_topic,
        "instruction": f"Closing stage '{closed_topic}' in #{channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="get_stage_instance",
    description="Retrieve details about the currently active Stage Instance in a Stage Channel (topic, started time, listeners, speakers).",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The name, mention, or ID of the Stage Channel."},
        },
        "required": ["channel_id"],
    },
    category="discord",
    subagent="community",
)
async def get_stage_instance(
    ctx: ToolContext,
    channel_id: Union[int, str],
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Stage instances are server-only."}

    channel = resolve_stage_channel(ctx.guild, channel_id)
    if not channel:
        return {"error": f"Stage channel '{channel_id}' was not found in this server."}

    instance = getattr(channel, "instance", None) or getattr(channel, "stage_instance", None)
    if not instance:
        return {
            "stage_channel": channel.name,
            "channel_id": channel.id,
            "is_active": False,
            "message": "No live stage instance is currently running in this channel.",
        }

    members = channel.members
    speakers = [m.display_name for m in members if getattr(m.voice, "suppress", False) is False]
    listeners = [m.display_name for m in members if getattr(m.voice, "suppress", True) is True]

    return {
        "stage_channel": channel.name,
        "channel_id": channel.id,
        "is_active": True,
        "topic": instance.topic,
        "speakers": speakers[:15],
        "speaker_count": len(speakers),
        "listeners_count": len(listeners),
        "total_members": len(members),
    }
