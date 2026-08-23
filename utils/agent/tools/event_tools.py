import datetime
import re
from typing import Dict, Any, List, Optional, Union
import discord
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.agent.tools.moderation_tools import BatchActionPlanView


def parse_event_time(time_str: str) -> Optional[datetime.datetime]:
    """Parses an ISO format or YYYY-MM-DD HH:MM string into a timezone-aware UTC datetime."""
    if not time_str:
        return None

    cleaned = time_str.strip()
    try:
        # Try standard ISO format
        dt = datetime.datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except Exception:
        pass

    # Try common format formats
    formats = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%d-%m-%Y %H:%M",
    ]
    for fmt in formats:
        try:
            dt = datetime.datetime.strptime(cleaned, fmt)
            return dt.replace(tzinfo=datetime.timezone.utc)
        except Exception:
            continue

    return None


def resolve_scheduled_event(
    events: List[discord.ScheduledEvent],
    event_id_or_name: Union[int, str],
) -> Optional[discord.ScheduledEvent]:
    """Resolves a scheduled event by ID or name."""
    s = str(event_id_or_name).strip()
    if s.isdigit():
        target_id = int(s)
        for ev in events:
            if ev.id == target_id:
                return ev

    q_lower = s.lower()
    for ev in events:
        if ev.name.lower() == q_lower:
            return ev

    for ev in events:
        if q_lower in ev.name.lower():
            return ev

    return None


@registry.register(
    name="list_scheduled_events",
    description="List all upcoming and active scheduled events in the server with dates, locations, and subscriber counts.",
    parameters={"type": "object", "properties": {}},
    category="admin",
    subagent="server_admin",
)
async def list_scheduled_events(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Scheduled events are only available in a server."}

    try:
        events = await ctx.guild.fetch_scheduled_events()
        event_data = []
        for ev in events:
            loc = "External"
            if ev.channel:
                loc = f"#{ev.channel.name} (<#{ev.channel.id}>)"
            elif ev.location:
                loc = ev.location

            event_data.append({
                "id": ev.id,
                "name": ev.name,
                "description": ev.description or "",
                "status": ev.status.name,
                "start_time": ev.start_time.strftime("%Y-%m-%d %H:%M UTC") if ev.start_time else "",
                "end_time": ev.end_time.strftime("%Y-%m-%d %H:%M UTC") if ev.end_time else None,
                "location": loc,
                "subscribers_count": ev.user_count or 0,
                "creator": ev.creator.display_name if ev.creator else "Unknown",
            })

        return {
            "server": ctx.guild.name,
            "total_events": len(event_data),
            "events": event_data,
        }
    except Exception as e:
        return {"error": f"Failed to list scheduled events: {str(e)}"}


@registry.register(
    name="create_scheduled_event",
    description="Schedule a new server event in a voice/stage channel or an external location with start and end times. Requires 'manage_events' permission. Stages creation into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The title of the scheduled event."},
            "start_time": {
                "type": "string",
                "description": "Start time in ISO format or 'YYYY-MM-DD HH:MM' in UTC (e.g. '2026-08-15 18:00').",
            },
            "location_type": {
                "type": "string",
                "enum": ["voice", "stage", "external"],
                "description": "Where the event takes place: 'voice' (voice channel), 'stage' (stage channel), or 'external' (custom location text / link).",
            },
            "channel_id": {
                "type": "integer",
                "description": "Channel ID for voice or stage events (required if location_type is voice or stage).",
            },
            "external_location": {
                "type": "string",
                "description": "Custom text/URL location (required if location_type is 'external', e.g. 'https://twitch.tv/dexel').",
            },
            "end_time": {
                "type": "string",
                "description": "End time in ISO format or 'YYYY-MM-DD HH:MM' in UTC (required for external events).",
            },
            "description": {"type": "string", "description": "Event description and details."},
            "reason": {"type": "string", "description": "Audit log reason for creating the event."},
        },
        "required": ["name", "start_time", "location_type"],
    },
    required_perm="manage_events",
    category="admin",
    subagent="server_admin",
)
async def create_scheduled_event(
    ctx: ToolContext,
    name: str,
    start_time: str,
    location_type: str,
    channel_id: Optional[int] = None,
    external_location: Optional[str] = None,
    end_time: Optional[str] = None,
    description: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Scheduled events can only be created in a server."}

    if not ctx.guild.me.guild_permissions.manage_events:
        return {"error": "Dexel lacks the 'Manage Events' permission."}

    parsed_start = parse_event_time(start_time)
    if not parsed_start:
        return {"error": f"Invalid start_time format '{start_time}'. Please provide 'YYYY-MM-DD HH:MM'."}

    parsed_end = parse_event_time(end_time) if end_time else None
    loc_type = location_type.lower().strip()
    target_channel = None
    entity_type = discord.EntityType.external

    if loc_type in ("voice", "voice_channel"):
        if not channel_id:
            return {"error": "channel_id is required when location_type is 'voice'."}
        target_channel = ctx.guild.get_channel(channel_id)
        if not target_channel or not isinstance(target_channel, discord.VoiceChannel):
            return {"error": f"Voice channel with ID {channel_id} not found."}
        entity_type = discord.EntityType.voice

    elif loc_type in ("stage", "stage_channel"):
        if not channel_id:
            return {"error": "channel_id is required when location_type is 'stage'."}
        target_channel = ctx.guild.get_channel(channel_id)
        if not target_channel or not isinstance(target_channel, discord.StageChannel):
            return {"error": f"Stage channel with ID {channel_id} not found."}
        entity_type = discord.EntityType.stage_instance

    else:
        # External
        if not external_location:
            return {"error": "external_location (URL or physical address) is required for external events."}
        if not parsed_end:
            # Discord API requires end_time for external events
            parsed_end = parsed_start + datetime.timedelta(hours=2)
        entity_type = discord.EntityType.external

    clean_name = name.strip()
    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Scheduled event creation requested'}"

    async def _execute_create_event():
        if entity_type == discord.EntityType.external:
            ev = await ctx.guild.create_scheduled_event(
                name=clean_name,
                start_time=parsed_start,
                end_time=parsed_end,
                entity_type=discord.EntityType.external,
                location=external_location,
                description=description or "",
                privacy_level=discord.PrivacyLevel.guild_only,
                reason=mod_reason,
            )
        else:
            ev = await ctx.guild.create_scheduled_event(
                name=clean_name,
                start_time=parsed_start,
                end_time=parsed_end,
                channel=target_channel,
                entity_type=entity_type,
                description=description or "",
                privacy_level=discord.PrivacyLevel.guild_only,
                reason=mod_reason,
            )
        return f"Created Scheduled Event **{ev.name}** (`{ev.id}`) [Start: {parsed_start.strftime('%Y-%m-%d %H:%M UTC')}]."

    loc_desc = external_location if entity_type == discord.EntityType.external else f"#{target_channel.name}"
    ctx.staged_actions.append({
        "name": "create_scheduled_event",
        "action_type": "📅 Create Scheduled Event",
        "target_name": clean_name,
        "target_id": "New Event",
        "reason": reason or "Scheduled event creation requested",
        "description": f"Create scheduled event '{clean_name}'",
        "impact_details": f"Location: {loc_desc}, Start: {parsed_start.strftime('%Y-%m-%d %H:%M UTC')}.",
        "hierarchy_check": "Passed",
        "func": _execute_create_event,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_scheduled_event",
        "event_name": clean_name,
        "location": loc_desc,
        "start_time": str(parsed_start),
        "instruction": f"Scheduled event '{clean_name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="edit_scheduled_event",
    description="Edit details, times, description, or location of an existing scheduled event. Requires 'manage_events' permission. Stages changes into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "event_id": {"type": "string", "description": "The name or ID of the scheduled event to edit."},
            "name": {"type": "string", "description": "New title for the event."},
            "start_time": {"type": "string", "description": "New start time ('YYYY-MM-DD HH:MM' in UTC)."},
            "end_time": {"type": "string", "description": "New end time ('YYYY-MM-DD HH:MM' in UTC)."},
            "description": {"type": "string", "description": "Updated event description."},
            "location": {"type": "string", "description": "Updated location for external events."},
            "reason": {"type": "string", "description": "Audit log reason for modifying the event."},
        },
        "required": ["event_id"],
    },
    required_perm="manage_events",
    category="admin",
    subagent="server_admin",
)
async def edit_scheduled_event(
    ctx: ToolContext,
    event_id: Union[int, str],
    name: Optional[str] = None,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    description: Optional[str] = None,
    location: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Scheduled events are server-only."}

    if not ctx.guild.me.guild_permissions.manage_events:
        return {"error": "Dexel lacks the 'Manage Events' permission."}

    events = await ctx.guild.fetch_scheduled_events()
    ev = resolve_scheduled_event(events, event_id)
    if not ev:
        return {"error": f"Scheduled event '{event_id}' not found."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Scheduled event edit requested'}"
    changes: Dict[str, Any] = {}
    if name is not None:
        changes["name"] = name.strip()
    if description is not None:
        changes["description"] = description
    if location is not None and ev.entity_type == discord.EntityType.external:
        changes["location"] = location
    if start_time is not None:
        p_start = parse_event_time(start_time)
        if p_start:
            changes["start_time"] = p_start
    if end_time is not None:
        p_end = parse_event_time(end_time)
        if p_end:
            changes["end_time"] = p_end

    if not changes:
        return {"error": "No modifications specified for the event."}

    async def _execute_edit_event():
        await ev.edit(reason=mod_reason, **changes)
        return f"Edited scheduled event **{ev.name}** (`{ev.id}`)."

    ctx.staged_actions.append({
        "name": "edit_scheduled_event",
        "action_type": "📅 Edit Scheduled Event",
        "target_name": ev.name,
        "target_id": str(ev.id),
        "reason": reason or "Scheduled event edit requested",
        "description": f"Edit scheduled event '{ev.name}'",
        "impact_details": f"Changes: {', '.join(f'{k}={v}' for k, v in changes.items())}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_event,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_scheduled_event",
        "event_name": ev.name,
        "changes": list(changes.keys()),
        "instruction": f"Edits to event '{ev.name}' are staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="delete_scheduled_event",
    description="Delete/cancel an existing scheduled event by name or ID. Requires 'manage_events' permission. Stages deletion into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "event_id": {"type": "string", "description": "The name or ID of the scheduled event to delete."},
            "reason": {"type": "string", "description": "Audit log reason for deleting the event."},
        },
        "required": ["event_id"],
    },
    required_perm="manage_events",
    category="admin",
    subagent="server_admin",
)
async def delete_scheduled_event(
    ctx: ToolContext,
    event_id: Union[int, str],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Scheduled events are server-only."}

    if not ctx.guild.me.guild_permissions.manage_events:
        return {"error": "Dexel lacks the 'Manage Events' permission."}

    events = await ctx.guild.fetch_scheduled_events()
    ev = resolve_scheduled_event(events, event_id)
    if not ev:
        return {"error": f"Scheduled event '{event_id}' not found."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Scheduled event deletion requested'}"

    async def _execute_delete_event():
        await ev.delete(reason=mod_reason)
        return f"Deleted scheduled event **{ev.name}** (`{ev.id}`)."

    ctx.staged_actions.append({
        "name": "delete_scheduled_event",
        "action_type": "🗑️ Delete Scheduled Event",
        "target_name": ev.name,
        "target_id": str(ev.id),
        "reason": reason or "Scheduled event deletion requested",
        "description": f"Delete scheduled event '{ev.name}'",
        "impact_details": f"Event ID: {ev.id}, Status: {ev.status.name}.",
        "hierarchy_check": "Passed",
        "func": _execute_delete_event,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "delete_scheduled_event",
        "event_name": ev.name,
        "event_id": ev.id,
        "instruction": f"Deletion of event '{ev.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="get_event_subscribers",
    description="Fetch the list of users who RSVP'd / subscribed to an upcoming scheduled event.",
    parameters={
        "type": "object",
        "properties": {
            "event_id": {"type": "string", "description": "The name or ID of the scheduled event."},
            "limit": {"type": "integer", "description": "Max number of subscribers to return (default 50)."},
        },
        "required": ["event_id"],
    },
    category="admin",
    subagent="server_admin",
)
async def get_event_subscribers(
    ctx: ToolContext,
    event_id: Union[int, str],
    limit: int = 50,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Scheduled events are server-only."}

    events = await ctx.guild.fetch_scheduled_events()
    ev = resolve_scheduled_event(events, event_id)
    if not ev:
        return {"error": f"Scheduled event '{event_id}' not found."}

    subscribers = []
    try:
        async for user in ev.subscribers(limit=min(max(1, limit), 100)):
            subscribers.append({
                "username": user.name,
                "display_name": getattr(user, "display_name", user.name),
                "user_id": user.id,
            })

        return {
            "event_name": ev.name,
            "event_id": ev.id,
            "subscribers_count": len(subscribers),
            "subscribers": subscribers,
        }
    except Exception as e:
        return {"error": f"Failed to fetch event subscribers: {str(e)}"}
