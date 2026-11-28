import re
from typing import Dict, Any, Optional, Union
import discord
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.agent.tools.discord_tools import caller_cannot_read
from utils.agent.tools.discord_tools import resolve_guild_member
from utils.agent.tools.moderation_tools import BatchActionPlanView


def resolve_guild_thread(guild: Optional[discord.Guild], thread_id_or_name: Union[int, str]) -> Optional[discord.Thread]:
    """Resolves a Discord Thread by ID, mention, or name."""
    if not guild or thread_id_or_name is None:
        return None

    if isinstance(thread_id_or_name, int):
        t = guild.get_thread(thread_id_or_name)
        if t:
            return t
        ch = guild.get_channel(thread_id_or_name)
        if isinstance(ch, discord.Thread):
            return ch
        return None

    s = str(thread_id_or_name).strip()
    clean_digits = re.sub(r"[<#>]", "", s)
    if clean_digits.isdigit():
        t_id = int(clean_digits)
        t = guild.get_thread(t_id)
        if t:
            return t
        ch = guild.get_channel(t_id)
        if isinstance(ch, discord.Thread):
            return ch

    q_lower = s.lower().lstrip("#")
    for t in guild.threads:
        if t.name.lower() == q_lower:
            return t

    for t in guild.threads:
        if q_lower in t.name.lower():
            return t

    return None


@registry.register(
    name="create_thread",
    description="Create a new thread in a text or forum channel, either standalone or attached to a message. Requires 'create_public_threads' or 'create_private_threads' permission. Stages the action into an Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The title of the new thread."},
            "channel_id": {"type": "integer", "description": "The ID of the parent channel. If omitted, uses current channel."},
            "message_id": {"type": "integer", "description": "Optional message ID to start the thread from an existing message."},
            "auto_archive_duration": {
                "type": "integer",
                "description": "Auto-archive duration in minutes (60, 1440, 4320, 10080). Defaults to 1440 (24h).",
            },
            "is_private": {"type": "boolean", "description": "Whether to make this thread private (default false)."},
            "reason": {"type": "string", "description": "Audit log reason for creating the thread."},
        },
        "required": ["name"],
    },
    required_perm="create_public_threads",
    category="admin",
    subagent="server_admin",
)
async def create_thread(
    ctx: ToolContext,
    name: str,
    channel_id: Optional[int] = None,
    message_id: Optional[int] = None,
    auto_archive_duration: int = 1440,
    is_private: bool = False,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Threads can only be created inside a server."}

    target_channel_id = channel_id or ctx.channel_id
    channel = ctx.guild.get_channel(target_channel_id)
    if not channel or not isinstance(channel, (discord.TextChannel, discord.ForumChannel, discord.VoiceChannel)):
        return {"error": f"Channel with ID {target_channel_id} does not support thread creation."}

    # Bot permission verification
    me = ctx.guild.me
    if is_private:
        if not me.guild_permissions.create_private_threads:
            return {"error": "Dexel lacks the 'Create Private Threads' permission in this server."}
    else:
        if not me.guild_permissions.create_public_threads:
            return {"error": "Dexel lacks the 'Create Public Threads' permission in this server."}

    allowed_durations = [60, 1440, 4320, 10080]
    archive_duration = auto_archive_duration if auto_archive_duration in allowed_durations else 1440
    clean_name = name.strip()
    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Thread creation requested'}"

    async def _execute_create_thread():
        if message_id and isinstance(channel, discord.TextChannel):
            try:
                target_msg = await channel.fetch_message(message_id)
                thread = await target_msg.create_thread(
                    name=clean_name,
                    auto_archive_duration=archive_duration,
                    reason=mod_reason,
                )
            except discord.NotFound:
                return f"Message ID {message_id} was not found to start thread from."
        else:
            thread_type = discord.ChannelType.private_thread if is_private else discord.ChannelType.public_thread
            thread = await channel.create_thread(
                name=clean_name,
                auto_archive_duration=archive_duration,
                type=thread_type,
                reason=mod_reason,
            )
        return f"Created thread **{thread.name}** (<#{thread.id}>) in <#{channel.id}> [Archive: {archive_duration}m, Private: {is_private}]."

    ctx.staged_actions.append({
        "name": "create_thread",
        "action_type": "🧵 Create Thread",
        "target_name": f"#{clean_name}",
        "target_id": "New Thread",
        "reason": reason or "Thread creation requested",
        "description": f"Create thread '{clean_name}' in #{channel.name}",
        "impact_details": f"Parent: #{channel.name}, Private: {is_private}, AutoArchive: {archive_duration}m.",
        "hierarchy_check": "Passed",
        "func": _execute_create_thread,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_thread",
        "thread_name": clean_name,
        "parent_channel": channel.name,
        "is_private": is_private,
        "instruction": f"Thread '{clean_name}' creation is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="edit_thread",
    description="Edit an existing thread's settings: name, archived state, locked status, auto-archive duration, or slowmode. Requires 'manage_threads' permission. Stages changes into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "thread_id": {"type": "string", "description": "The name, mention, or ID of the thread to edit."},
            "name": {"type": "string", "description": "New title for the thread."},
            "archived": {"type": "boolean", "description": "Whether the thread should be archived (closed) or unarchived."},
            "locked": {"type": "boolean", "description": "Whether the thread should be locked (only moderators can speak)."},
            "auto_archive_duration": {"type": "integer", "description": "Auto-archive duration in minutes (60, 1440, 4320, 10080)."},
            "slowmode_delay": {"type": "integer", "description": "Slowmode delay in seconds (0 to 21600)."},
            "reason": {"type": "string", "description": "Audit log reason for editing the thread."},
        },
        "required": ["thread_id"],
    },
    required_perm="manage_threads",
    category="admin",
    subagent="server_admin",
)
async def edit_thread(
    ctx: ToolContext,
    thread_id: Union[int, str],
    name: Optional[str] = None,
    archived: Optional[bool] = None,
    locked: Optional[bool] = None,
    auto_archive_duration: Optional[int] = None,
    slowmode_delay: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Threads can only be edited inside a server."}

    thread = resolve_guild_thread(ctx.guild, thread_id)
    if not thread:
        return {"error": f"Thread '{thread_id}' not found in this server."}

    if not ctx.guild.me.guild_permissions.manage_threads:
        return {"error": "Dexel lacks the 'Manage Threads' permission."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Thread edit requested'}"
    changes = {}
    if name is not None:
        changes["name"] = name.strip()
    if archived is not None:
        changes["archived"] = archived
    if locked is not None:
        changes["locked"] = locked
    if auto_archive_duration is not None and auto_archive_duration in (60, 1440, 4320, 10080):
        changes["auto_archive_duration"] = auto_archive_duration
    if slowmode_delay is not None:
        changes["slowmode_delay"] = max(0, min(slowmode_delay, 21600))

    if not changes:
        return {"error": "No valid modifications were specified for the thread."}

    async def _execute_edit_thread():
        await thread.edit(reason=mod_reason, **changes)
        return f"Updated thread **{thread.name}** (<#{thread.id}>) [Changes: {', '.join(f'{k}={v}' for k, v in changes.items())}]."

    ctx.staged_actions.append({
        "name": "edit_thread",
        "action_type": "🧵 Edit Thread",
        "target_name": f"#{thread.name}",
        "target_id": str(thread.id),
        "reason": reason or "Thread edit requested",
        "description": f"Edit thread '{thread.name}'",
        "impact_details": f"Modifications: {', '.join(f'{k}={v}' for k, v in changes.items())}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_thread,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_thread",
        "thread_name": thread.name,
        "changes": changes,
        "instruction": f"Edits to thread '{thread.name}' are staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="manage_thread_member",
    description="Add or remove a member from a thread. Requires 'manage_threads' permission.",
    parameters={
        "type": "object",
        "properties": {
            "thread_id": {"type": "string", "description": "The name, mention, or ID of the thread."},
            "user_id": {"type": "string", "description": "The member to add or remove."},
            "action": {
                "type": "string",
                "enum": ["add", "remove"],
                "description": "Whether to 'add' or 'remove' the member from the thread.",
            },
        },
        "required": ["thread_id", "user_id", "action"],
    },
    required_perm="manage_threads",
    category="admin",
    subagent="server_admin",
)
async def manage_thread_member(
    ctx: ToolContext,
    thread_id: Union[int, str],
    user_id: Union[int, str],
    action: str,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Thread member management is server-only."}

    thread = resolve_guild_thread(ctx.guild, thread_id)
    if not thread:
        return {"error": f"Thread '{thread_id}' not found."}

    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' not found in this server."}

    act = action.lower().strip()
    if act not in ("add", "remove"):
        return {"error": f"Invalid action '{action}'. Must be 'add' or 'remove'."}

    async def _execute_thread_member():
        if act == "add":
            await thread.add_user(member)
            return f"Added {member.mention} to thread **{thread.name}** (<#{thread.id}>)."
        else:
            await thread.remove_user(member)
            return f"Removed {member.mention} from thread **{thread.name}** (<#{thread.id}>)."

    ctx.staged_actions.append({
        "name": "manage_thread_member",
        "action_type": f"🧵 {'Add Member to' if act == 'add' else 'Remove Member from'} Thread",
        "target_name": member.display_name,
        "target_id": member.id,
        "reason": f"{act.capitalize()} {member.display_name} in #{thread.name}",
        "description": f"{act.capitalize()} {member.display_name} in thread #{thread.name}",
        "impact_details": f"{'Grants access to' if act == 'add' else 'Removes access from'} thread #{thread.name} for {member.display_name}.",
        "hierarchy_check": "Passed",
        "func": _execute_thread_member,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "manage_thread_member",
        "thread_name": thread.name,
        "member": member.display_name,
        "operation": act,
        "instruction": f"{act.capitalize()}ing {member.display_name} in thread '{thread.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="list_guild_threads",
    description="List all active threads across the server, or active/archived threads in a specific text/forum channel.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "integer", "description": "Optional parent channel ID to filter threads for a specific channel."},
            "include_archived": {"type": "boolean", "description": "Whether to fetch archived threads for the specified channel (default false)."},
        },
    },
    category="admin",
    subagent="server_admin",
)
async def list_guild_threads(
    ctx: ToolContext,
    channel_id: Optional[int] = None,
    include_archived: bool = False,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Thread listing is server-only."}

    threads_data = []

    # If specific channel
    if channel_id:
        target_channel = ctx.guild.get_channel(channel_id)
        if not target_channel:
            return {"error": f"Channel ID {channel_id} was not found in this server."}
        denied = caller_cannot_read(ctx, target_channel)
        if denied:
            return {"error": denied}

        # Active threads in this channel
        channel_threads = [t for t in ctx.guild.threads
                           if t.parent_id == target_channel.id and not caller_cannot_read(ctx, t)]
        for t in channel_threads:
            threads_data.append({
                "id": t.id,
                "name": t.name,
                "parent_channel": target_channel.name,
                "is_archived": t.archived,
                "is_locked": t.locked,
                "message_count": t.message_count,
                "member_count": t.member_count,
                "auto_archive_duration": t.auto_archive_duration,
            })

        if include_archived and hasattr(target_channel, "archived_threads"):
            try:
                async for arch_thread in target_channel.archived_threads(limit=25):
                    if not any(d["id"] == arch_thread.id for d in threads_data):
                        threads_data.append({
                            "id": arch_thread.id,
                            "name": arch_thread.name,
                            "parent_channel": target_channel.name,
                            "is_archived": True,
                            "is_locked": arch_thread.locked,
                            "message_count": arch_thread.message_count,
                            "member_count": arch_thread.member_count,
                            "auto_archive_duration": arch_thread.auto_archive_duration,
                        })
            except Exception:
                pass

        return {
            "channel_name": target_channel.name,
            "total_threads": len(threads_data),
            "threads": threads_data[:30],
        }

    # All active server threads
    for t in ctx.guild.threads:
        if caller_cannot_read(ctx, t):
            continue  # private threads and threads in hidden channels stay hidden
        parent_name = t.parent.name if t.parent else "Unknown"
        threads_data.append({
            "id": t.id,
            "name": t.name,
            "parent_channel": parent_name,
            "is_archived": t.archived,
            "is_locked": t.locked,
            "message_count": t.message_count,
            "member_count": t.member_count,
        })

    return {
        "server": ctx.guild.name,
        "total_active_threads": len(threads_data),
        "threads": threads_data[:40],
    }


@registry.register(
    name="join_thread",
    description="Make Dexel AI bot join an active thread to read and respond to messages within it.",
    parameters={
        "type": "object",
        "properties": {
            "thread_id": {"type": "string", "description": "The name, mention, or ID of the thread to join."},
        },
        "required": ["thread_id"],
    },
    category="admin",
    subagent="server_admin",
)
async def join_thread(
    ctx: ToolContext,
    thread_id: Union[int, str],
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Threads are server-only."}

    thread = resolve_guild_thread(ctx.guild, thread_id)
    if not thread:
        return {"error": f"Thread '{thread_id}' was not found in this server."}

    try:
        await thread.join()
        return {
            "status": "success",
            "thread_name": thread.name,
            "thread_id": thread.id,
            "message": f"Successfully joined thread **{thread.name}** (<#{thread.id}>).",
        }
    except Exception as e:
        return {"error": f"Failed to join thread '{thread.name}': {str(e)}"}


@registry.register(
    name="leave_thread",
    description="Make Dexel AI bot leave a thread.",
    parameters={
        "type": "object",
        "properties": {
            "thread_id": {"type": "string", "description": "The name, mention, or ID of the thread to leave."},
        },
        "required": ["thread_id"],
    },
    category="admin",
    subagent="server_admin",
)
async def leave_thread(
    ctx: ToolContext,
    thread_id: Union[int, str],
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Threads are server-only."}

    thread = resolve_guild_thread(ctx.guild, thread_id)
    if not thread:
        return {"error": f"Thread '{thread_id}' was not found in this server."}

    try:
        await thread.leave()
        return {
            "status": "success",
            "thread_name": thread.name,
            "thread_id": thread.id,
            "message": f"Successfully left thread **{thread.name}** (<#{thread.id}>).",
        }
    except Exception as e:
        return {"error": f"Failed to leave thread '{thread.name}': {str(e)}"}

