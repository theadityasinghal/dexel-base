import re
from typing import Dict, Any, Optional, Union
import discord
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.agent.tools.discord_tools import resolve_guild_member
from utils.agent.tools.moderation_tools import BatchActionPlanView


def resolve_guild_voice_channel(
    guild: Optional[discord.Guild],
    channel_id_or_name: Optional[Union[int, str, float]],
) -> Optional[Union[discord.VoiceChannel, discord.StageChannel]]:
    """Resolves a voice or stage channel by ID, mention, or name (case-insensitive) with float/scientific notation tolerance."""
    if not guild or channel_id_or_name is None:
        return None

    s = str(channel_id_or_name).strip()

    # 1. Direct integer/digits check
    clean_digits = re.sub(r"[<#>]", "", s)
    if clean_digits.isdigit():
        target_id = int(clean_digits)
        ch = guild.get_channel(target_id)
        if isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
            return ch

    # 2. Float / scientific notation tolerance (e.g. 1.5165027988150702e+18)
    try:
        f_val = float(s)
        int_approx = int(f_val)
        ch = guild.get_channel(int_approx)
        if isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
            return ch
        # Check closest match among voice/stage channels if precision lost
        for vc in guild.voice_channels + guild.stage_channels:
            if abs(vc.id - int_approx) < 2000:
                return vc
    except (ValueError, OverflowError):
        pass

    # 3. Exact name match (case-insensitive)
    q_lower = s.lower().lstrip("#")
    for vc in guild.voice_channels:
        if vc.name.lower() == q_lower:
            return vc
    for sc in guild.stage_channels:
        if sc.name.lower() == q_lower:
            return sc

    # 4. Substring name match
    for vc in guild.voice_channels:
        if q_lower in vc.name.lower():
            return vc
    for sc in guild.stage_channels:
        if q_lower in sc.name.lower():
            return sc

    return None


@registry.register(
    name="move_member_voice",
    description="Move a connected member from their current voice channel to another target voice/stage channel. Requires 'move_members' permission.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The member to move (name, mention, or ID)."},
            "channel_id": {"type": "string", "description": "The target voice or stage channel name, mention, or ID."},
            "reason": {"type": "string", "description": "Audit log reason for moving the member."},
        },
        "required": ["user_id", "channel_id"],
    },
    required_perm="move_members",
    category="moderation",
    subagent="moderation",
)
async def move_member_voice(
    ctx: ToolContext,
    user_id: Union[int, str],
    channel_id: Union[int, str, float],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Voice operations are server-only."}

    if not ctx.guild.me.guild_permissions.move_members:
        return {"error": "Dexel lacks the 'Move Members' permission in this server."}

    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' was not found."}

    if not member.voice or not member.voice.channel:
        return {"error": f"Member **{member.display_name}** is not currently connected to any voice channel."}

    target_channel = resolve_guild_voice_channel(ctx.guild, channel_id)
    if not target_channel:
        return {"error": f"Target voice channel '{channel_id}' was not found."}

    # Role hierarchy check
    if ctx.author != ctx.guild.owner and member.top_role >= ctx.author.top_role:
        return {"error": f"You cannot move member '{member.display_name}' who holds a role higher than or equal to yours."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Voice move requested'}"

    async def _execute_move():
        await member.move_to(target_channel, reason=mod_reason)
        return f"Moved {member.mention} to voice channel **#{target_channel.name}**."

    ctx.staged_actions.append({
        "name": "move_member_voice",
        "action_type": "🔊 Move Member Voice",
        "target_name": member.display_name,
        "target_id": member.id,
        "reason": reason or "Voice move requested",
        "description": f"Move {member.display_name} to #{target_channel.name}",
        "impact_details": f"Moves {member.display_name} from #{member.voice.channel.name if member.voice and member.voice.channel else 'current VC'} to #{target_channel.name}.",
        "hierarchy_check": "Passed",
        "func": _execute_move,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "move_member_voice",
        "member": member.display_name,
        "target_channel": target_channel.name,
        "instruction": f"Moving {member.display_name} to #{target_channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="disconnect_member_voice",
    description="Disconnect/kick a member from their current voice channel. Requires 'move_members' permission.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The member to disconnect (name, mention, or ID)."},
            "reason": {"type": "string", "description": "Audit log reason for disconnecting the member."},
        },
        "required": ["user_id"],
    },
    required_perm="move_members",
    category="moderation",
    subagent="moderation",
)
async def disconnect_member_voice(
    ctx: ToolContext,
    user_id: Union[int, str],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Voice operations are server-only."}

    if not ctx.guild.me.guild_permissions.move_members:
        return {"error": "Dexel lacks the 'Move Members' permission in this server."}

    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' was not found."}

    if not member.voice or not member.voice.channel:
        return {"error": f"Member **{member.display_name}** is not connected to any voice channel."}

    if ctx.author != ctx.guild.owner and member.top_role >= ctx.author.top_role:
        return {"error": f"You cannot disconnect member '{member.display_name}' who holds a role higher than or equal to yours."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Voice disconnect requested'}"

    async def _execute_disconnect():
        await member.move_to(None, reason=mod_reason)
        return f"Disconnected {member.mention} from voice channel."

    ctx.staged_actions.append({
        "name": "disconnect_member_voice",
        "action_type": "🔌 Disconnect Member Voice",
        "target_name": member.display_name,
        "target_id": member.id,
        "reason": reason or "Voice disconnect requested",
        "description": f"Disconnect {member.display_name} from voice",
        "impact_details": f"Disconnects {member.display_name} from #{member.voice.channel.name if member.voice and member.voice.channel else 'voice'}.",
        "hierarchy_check": "Passed",
        "func": _execute_disconnect,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "disconnect_member_voice",
        "member": member.display_name,
        "instruction": f"Disconnecting {member.display_name} from voice is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="mute_member_voice",
    description="Server-mute or server-deafen a member in voice channels. Requires 'mute_members' or 'deafen_members' permission.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The member to mute or deafen."},
            "mute": {"type": "boolean", "description": "Set server-mute status (True to mute, False to unmute)."},
            "deafen": {"type": "boolean", "description": "Set server-deafen status (True to deafen, False to undeafen)."},
            "reason": {"type": "string", "description": "Audit log reason for the voice state change."},
        },
        "required": ["user_id"],
    },
    required_perm="mute_members",
    category="moderation",
    subagent="moderation",
)
async def mute_member_voice(
    ctx: ToolContext,
    user_id: Union[int, str],
    mute: Optional[bool] = None,
    deafen: Optional[bool] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Voice operations are server-only."}

    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' was not found."}

    if not member.voice:
        return {"error": f"Member **{member.display_name}** is not in a voice channel."}

    if ctx.author != ctx.guild.owner and member.top_role >= ctx.author.top_role:
        return {"error": f"You cannot modify the voice state of member '{member.display_name}' who holds a role higher than or equal to yours."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Voice state change requested'}"
    changes: Dict[str, Any] = {}
    if mute is not None:
        if not ctx.guild.me.guild_permissions.mute_members:
            return {"error": "Dexel lacks the 'Mute Members' permission."}
        changes["mute"] = mute

    if deafen is not None:
        if not ctx.guild.me.guild_permissions.deafen_members:
            return {"error": "Dexel lacks the 'Deafen Members' permission."}
        changes["deafen"] = deafen

    if not changes:
        return {"error": "Specify at least one of 'mute' or 'deafen'."}

    desc_plan = [f"{k}={v}" for k, v in changes.items()]

    async def _execute_mute_voice():
        await member.edit(reason=mod_reason, **changes)
        return f"Updated voice state for {member.mention}: {', '.join(desc_plan)}."

    ctx.staged_actions.append({
        "name": "mute_member_voice",
        "action_type": "🔇 Mute/Deafen Member Voice",
        "target_name": member.display_name,
        "target_id": member.id,
        "reason": reason or "Voice state change requested",
        "description": f"Mute/deafen {member.display_name} in voice",
        "impact_details": f"Sets {', '.join(desc_plan)} for {member.display_name}.",
        "hierarchy_check": "Passed",
        "func": _execute_mute_voice,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "mute_member_voice",
        "member": member.display_name,
        "changes": desc_plan,
        "instruction": f"Modifying voice state for {member.display_name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="change_bot_voice_state",
    description="Connect the bot to a voice channel or disconnect from current voice channel.",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["connect", "disconnect"],
                "description": "Action to perform: 'connect' or 'disconnect'.",
            },
            "channel_id": {
                "type": "string",
                "description": "Voice channel name, mention, or ID to connect to (e.g. 'General', '123456...'). If omitted, connects to the caller's current voice channel.",
            },
            "self_deaf": {"type": "boolean", "description": "Whether to self-deafen upon connecting (default true)."},
        },
        "required": ["action"],
    },
    required_perm="move_members",
    category="general",
    subagent="general",
)
async def change_bot_voice_state(
    ctx: ToolContext,
    action: str,
    channel_id: Optional[Union[int, str, float]] = None,
    self_deaf: bool = True,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Voice connection is server-only."}

    act = action.lower().strip()
    voice_client = ctx.guild.voice_client

    if act == "disconnect":
        if not voice_client:
            return {"status": "info", "message": "Bot is not connected to any voice channel in this server."}
        await voice_client.disconnect(force=True)
        return {"status": "success", "message": "Disconnected from voice channel."}

    elif act == "connect":
        target_channel = None
        if channel_id is not None:
            target_channel = resolve_guild_voice_channel(ctx.guild, channel_id)

        if not target_channel:
            # Check if caller is in a voice channel
            if hasattr(ctx.author, "voice") and ctx.author.voice and ctx.author.voice.channel:
                target_channel = ctx.author.voice.channel
            elif not channel_id and ctx.guild.voice_channels:
                target_channel = ctx.guild.voice_channels[0]

        if not target_channel:
            return {"error": f"Voice channel '{channel_id}' not found and caller is not connected to any voice channel."}

        if not target_channel.permissions_for(ctx.guild.me).connect:
            return {"error": f"Dexel lacks permission to connect to #{target_channel.name}."}

        try:
            if voice_client:
                if voice_client.channel.id == target_channel.id:
                    return {"status": "info", "message": f"Already connected to #{target_channel.name}."}
                await voice_client.move_to(target_channel)
            else:
                await target_channel.connect(self_deaf=self_deaf)

            return {
                "status": "success",
                "channel": target_channel.name,
                "message": f"Connected to voice channel **#{target_channel.name}** [Self-Deaf: {self_deaf}].",
            }
        except Exception as e:
            return {"error": f"Failed to connect to #{target_channel.name}: {str(e)}"}
    else:
        return {"error": f"Invalid action '{action}'. Must be 'connect' or 'disconnect'."}


# ==========================================
# VOICE CHANNEL CUSTOM STATUS (Discord.py 2.4+)
# ==========================================

@registry.register(
    name="get_voice_channel_status",
    description="Retrieve the current custom status message set on a voice channel.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The name, mention, or ID of the voice channel."},
        },
        "required": ["channel_id"],
    },
    category="discord",
    subagent="community",
)
async def get_voice_channel_status(
    ctx: ToolContext,
    channel_id: Union[int, str],
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Voice channel status is server-only."}

    channel = resolve_guild_voice_channel(ctx.guild, channel_id)
    if not channel:
        return {"error": f"Voice channel '{channel_id}' was not found in this server."}

    current_status = getattr(channel, "status", None)
    return {
        "channel_name": channel.name,
        "channel_id": channel.id,
        "status": current_status or "None (No status set)",
        "has_status": bool(current_status),
    }


@registry.register(
    name="set_voice_channel_status",
    description=(
        "Set or clear the custom status message on a voice channel (e.g. 'Chilling & Gaming', 'Study Session'). "
        "Requires 'set_voice_channel_status' or 'manage_channels' permission. Stages change into Action Plan."
    ),
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The name, mention, or ID of the voice channel."},
            "status": {"type": "string", "description": "The status message (up to 500 chars), or empty string / 'clear' to remove status."},
            "reason": {"type": "string", "description": "Audit log reason for changing voice status."},
        },
        "required": ["channel_id", "status"],
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def set_voice_channel_status(
    ctx: ToolContext,
    channel_id: Union[int, str],
    status: str,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Voice channel status is server-only."}

    channel = resolve_guild_voice_channel(ctx.guild, channel_id)
    if not channel:
        return {"error": f"Voice channel '{channel_id}' was not found in this server."}

    if not hasattr(channel, "set_status"):
        return {"error": "Voice channel status API is not supported on this discord.py runtime version."}

    clean_status = status.strip()
    is_clearing = clean_status.lower() in ("", "clear", "none", "null")
    target_status = None if is_clearing else clean_status[:500]

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Voice status update requested'}"

    async def _execute_set_status():
        await channel.set_status(target_status, reason=mod_reason)
        if target_status:
            return f"Set voice channel status on <#{channel.id}> to **'{target_status}'**."
        else:
            return f"Cleared voice channel status on <#{channel.id}>."

    ctx.staged_actions.append({
        "name": "set_voice_channel_status",
        "action_type": "📢 Set Voice Status",
        "target_name": f"#{channel.name}",
        "target_id": str(channel.id),
        "reason": reason or "Voice status update requested",
        "description": f"{'Clear' if is_clearing else 'Set'} voice status on #{channel.name} to '{target_status or 'None'}'",
        "impact_details": f"Voice Channel: #{channel.name}, Status: {target_status or 'Cleared'}.",
        "hierarchy_check": "Passed",
        "func": _execute_set_status,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "set_voice_channel_status",
        "channel_name": channel.name,
        "new_status": target_status,
        "instruction": f"{'Clearing' if is_clearing else 'Setting'} voice status on #{channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


