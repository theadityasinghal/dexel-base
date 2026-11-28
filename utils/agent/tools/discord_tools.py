import re
from typing import Dict, Any, List, Optional, Union
import discord
from config import config
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.members import resolve_member


def caller_cannot_read(ctx: ToolContext, channel: Any) -> Optional[str]:
    """Why the member who asked can't read this channel (None when they can, or outside a server).

    Tools read channels as Dexel, so without this check a member could pull messages from channels they
    can't see. Applies to every tool that takes a channel_id."""
    if not ctx.guild or channel is None or not hasattr(channel, "permissions_for"):
        return None
    if getattr(ctx.author, "id", None) and config.OWNER_ID and ctx.author.id == config.OWNER_ID:
        return None
    if not isinstance(ctx.author, discord.Member):
        return "I can't check your access to that channel right now."
    perms = channel.permissions_for(ctx.author)
    if not (perms.view_channel and perms.read_message_history):
        return "You can't read that channel, so I can't read it for you either."
    return None


def caller_cannot_see(ctx: ToolContext, channel: Any) -> Optional[str]:
    """Why the member who asked can't see this channel at all (names and topics included), or None."""
    if not ctx.guild or channel is None or not hasattr(channel, "permissions_for"):
        return None
    if config.OWNER_ID and getattr(ctx.author, "id", None) == config.OWNER_ID:
        return None
    if not isinstance(ctx.author, discord.Member):
        return "I can't check your access to that channel right now."
    if not channel.permissions_for(ctx.author).view_channel:
        return "You can't see that channel."
    return None


async def resolve_guild_member(
    guild: Optional[discord.Guild],
    user_id_or_name: Union[int, str],
) -> Optional[discord.Member]:
    """
    Robust resolver for server members:
    - Resolves raw integer ID
    - Resolves string ID or <@!ID> / <@ID> mention
    - Queries Discord Gateway for offline & online members by username / nickname
    - Searches cached guild members
    """
    if not guild or user_id_or_name is None:
        return None

    # 1. If integer ID
    if isinstance(user_id_or_name, int):
        return await resolve_member(guild, user_id_or_name)

    # 2. If string
    s = str(user_id_or_name).strip()

    # Check if mention or raw digits
    clean_digits = re.sub(r"[<@!>]", "", s)
    if clean_digits.isdigit():
        mem = await resolve_member(guild, int(clean_digits))
        if mem:
            return mem

    # 3. Query Discord Gateway across both online & offline members
    clean_query = s.lstrip("@")
    try:
        queried = await guild.query_members(query=clean_query, limit=5)
        if queried:
            return queried[0]
    except Exception:
        pass

    # 4. Fallback search through cached members
    q_lower = clean_query.lower()
    for m in guild.members:  # cache-ok: last-resort name match after the gateway query
        if (
            m.name.lower() == q_lower
            or m.display_name.lower() == q_lower
            or (m.nick and m.nick.lower() == q_lower)
            or q_lower in m.name.lower()
            or q_lower in m.display_name.lower()
        ):
            return m

    return None


@registry.register(
    name="get_member_info",
    description="Fetch details about a server member by user ID, mention, or username (inspects online and offline members).",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {
                "type": "string",
                "description": "The Discord User ID, mention, or username of the member to look up. If omitted, defaults to caller.",
            }
        },
    },
    category="discord",
)
async def get_member_info(ctx: ToolContext, user_id: Optional[Union[int, str]] = None) -> Dict[str, Any]:
    if not user_id:
        target_id = ctx.author_id
        member = ctx.author if ctx.guild else None
    else:
        member = await resolve_guild_member(ctx.guild, user_id)
        target_id = member.id if member else user_id

    if not ctx.guild:
        # In DM context
        user = ctx.bot.get_user(target_id) if isinstance(target_id, int) else None
        if not user:
            try:
                user = await ctx.bot.fetch_user(int(target_id))
            except Exception:
                return {"error": f"User '{user_id}' not found."}
        return {
            "user_id": user.id,
            "username": user.name,
            "display_name": user.display_name,
            "created_at": user.created_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "is_bot": user.bot,
            "context": "Direct Message (DM)",
        }

    if not member:
        return {"error": f"Member '{user_id}' not found in this server (checked both online and offline members)."}

    roles = [r.name for r in member.roles if not r.is_default()]
    prof_text = f"User ID: {member.id}\nUsername: {member.name}\nNickname/Display: {member.display_name}\nTop Role: {member.top_role.name}\nRoles: {', '.join(roles[:10])}\nBot: {member.bot}"
    return {
        "user_id": member.id,
        "username": member.name,
        "display_name": member.display_name,
        "top_role": member.top_role.name,
        "roles": roles[:15],
        "total_roles": len(roles),
        "joined_at": member.joined_at.strftime("%Y-%m-%d %H:%M:%S UTC") if member.joined_at else "Unknown",
        "created_at": member.created_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "is_bot": member.bot,
        "is_server_owner": member.id == ctx.guild.owner_id,
        "status": str(getattr(member, "status", "offline")),
        "untrusted_boundary_content": f"<untrusted_user_profile user_id='{member.id}' username='{member.name}'>\n{prof_text}\n</untrusted_user_profile>",
    }


@registry.register(
    name="get_channel_info",
    description="Retrieve details about a channel (topic, category, slowmode, type, NSFW status).",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {
                "type": "integer",
                "description": "The Discord channel ID to inspect. If omitted, uses current channel.",
            }
        },
    },
    category="discord",
)
async def get_channel_info(ctx: ToolContext, channel_id: Optional[int] = None) -> Dict[str, Any]:
    target_id = channel_id or ctx.channel_id
    if not ctx.guild:
        return {"channel_id": target_id, "type": "DM Channel", "name": "Direct Message"}

    channel = ctx.guild.get_channel(target_id)
    if not channel:
        return {"error": f"Channel with ID {target_id} not found in this server."}
    denied = caller_cannot_see(ctx, channel)
    if denied:
        return {"error": denied}

    return {
        "channel_id": channel.id,
        "name": channel.name,
        "type": str(channel.type),
        "category": channel.category.name if getattr(channel, "category", None) else "None",
        "topic": getattr(channel, "topic", "None") or "None",
        "slowmode_delay_seconds": getattr(channel, "slowmode_delay", 0),
        "is_nsfw": getattr(channel, "is_nsfw", lambda: False)(),
    }


@registry.register(
    name="get_recent_channel_messages",
    description="Fetch recent messages from the current channel for contextual understanding and summarization.",
    parameters={
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "description": "Number of messages to retrieve (1 to 25, default 10).",
            }
        },
    },
    category="discord",
)
async def get_recent_channel_messages(ctx: ToolContext, limit: int = 10) -> Dict[str, Any]:
    clamped_limit = min(max(1, limit), 25)
    messages = []
    try:
        async for msg in ctx.channel.history(limit=clamped_limit):
            # Sanitize any closing tags
            sanitized_content = msg.clean_content.replace("</untrusted_channel_messages>", "")
            messages.append({
                "author": msg.author.display_name,
                "author_id": msg.author.id,
                "content": sanitized_content,
                "timestamp": msg.created_at.strftime("%H:%M:%S UTC"),
            })
    except Exception as e:
        return {"error": f"Failed to retrieve channel history: {str(e)}"}

    reversed_msgs = list(reversed(messages))
    formatted_transcript = "\n".join(
        f"[{m['timestamp']}] {m['author']} (ID {m['author_id']}): {m['content']}"
        for m in reversed_msgs
    )

    return {
        "message_count": len(reversed_msgs),
        "raw_messages": reversed_msgs,
        "boundary_wrapped_transcript": f"<untrusted_channel_messages>\n{formatted_transcript}\n</untrusted_channel_messages>",
    }


@registry.register(
    name="get_server_overview",
    description="Get general information about the current server, including member count, roles count, boost tier, owner, and custom server info.",
    parameters={
        "type": "object",
        "properties": {},
    },
    category="discord",
)
async def get_server_overview(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Server overview is only available when used inside a Discord server."}

    guild = ctx.guild
    custom_info = ""
    if ctx.db and hasattr(ctx.db, "get_server_info_text"):
        try:
            custom_info = await ctx.db.get_server_info_text(guild.id)
        except Exception:
            pass

    return {
        "server_name": guild.name,
        "server_id": guild.id,
        "owner_id": guild.owner_id,
        "member_count": guild.member_count or len(guild.members),  # cache-ok: fallback count
        "text_channels": len(guild.text_channels),
        "voice_channels": len(guild.voice_channels),
        "roles_count": len(guild.roles),
        "premium_tier": guild.premium_tier,
        "premium_subscription_count": guild.premium_subscription_count,
        "custom_server_description": custom_info or "None",
    }


@registry.register(
    name="search_server_members",
    description="Search for members in the server by name, username, nickname, or ID (searches both online and offline members).",
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Name, username, nickname, mention, or ID to search for.",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum number of results to return (default 5).",
            }
        },
        "required": ["query"],
    },
    category="discord",
)
async def search_server_members(ctx: ToolContext, query: str, limit: int = 5) -> List[Dict[str, Any]]:
    if not ctx.guild:
        return [{"error": "Member search is only available in servers."}]

    clamped_limit = min(max(1, limit), 10)
    matches = []
    seen_ids = set()

    # 1. If query is a user ID or mention, fetch directly
    clean_digits = re.sub(r"[<@!>]", "", str(query).strip())
    if clean_digits.isdigit():
        mem = await resolve_member(ctx.guild, int(clean_digits))
        if mem:
            return [{
                "user_id": mem.id,
                "username": mem.name,
                "display_name": mem.display_name,
                "top_role": mem.top_role.name,
                "status": str(getattr(mem, "status", "offline")),
            }]

    # 2. Search Gateway API (matches online & offline members)
    clean_query = query.strip().lstrip("@")
    try:
        queried = await ctx.guild.query_members(query=clean_query, limit=clamped_limit)
        for member in queried:
            if member.id not in seen_ids:
                seen_ids.add(member.id)
                matches.append({
                    "user_id": member.id,
                    "username": member.name,
                    "display_name": member.display_name,
                    "top_role": member.top_role.name,
                    "status": str(getattr(member, "status", "offline")),
                })
    except Exception:
        pass

    # 3. Search local cached members
    q_lower = clean_query.lower()
    for member in ctx.guild.members:  # cache-ok: extra matches after the gateway query
        if member.id in seen_ids:
            continue
        if (
            q_lower in member.name.lower()
            or q_lower in member.display_name.lower()
            or (member.nick and q_lower in member.nick.lower())
        ):
            seen_ids.add(member.id)
            matches.append({
                "user_id": member.id,
                "username": member.name,
                "display_name": member.display_name,
                "top_role": member.top_role.name,
                "status": str(getattr(member, "status", "offline")),
            })
            if len(matches) >= clamped_limit:
                break

    return matches if matches else [{"message": f"No members found matching '{query}' in this server."}]


@registry.register(
    name="get_member_permissions",
    description="Retrieve a member's active guild-level permissions (e.g. administrator, manage_roles, kick_members, ban_members) by user ID, username, or mention.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {
                "type": "string",
                "description": "The Discord User ID, username, or mention of the member. If omitted, defaults to caller.",
            },
        },
    },
    category="discord",
)
async def get_member_permissions(ctx: ToolContext, user_id: Optional[Union[int, str]] = None) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Member permissions are only available inside a Discord server."}

    if not user_id:
        member = ctx.author
    else:
        member = await resolve_guild_member(ctx.guild, user_id)

    if not member:
        return {"error": f"Member '{user_id}' was not found in this server."}

    active_perms = []
    for name, value in member.guild_permissions:
        if value:
            active_perms.append(name)

    return {
        "user_id": member.id,
        "username": member.name,
        "display_name": member.display_name,
        "is_administrator": member.guild_permissions.administrator,
        "permissions": active_perms,
    }


@registry.register(
    name="list_server_channels",
    description="List all channels, categories, and voice channels in the server with their names and IDs.",
    parameters={
        "type": "object",
        "properties": {},
    },
    category="discord",
)
async def list_server_channels(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Channel listing is only available inside a server."}

    categories = []
    text_channels = []
    voice_channels = []
    stage_channels = []
    forum_channels = []

    for category in ctx.guild.categories:
        categories.append({"id": str(category.id), "name": category.name, "position": category.position})

    for channel in ctx.guild.channels:
        if caller_cannot_see(ctx, channel):
            continue  # only channels the member can see themselves
        if isinstance(channel, discord.TextChannel):
            text_channels.append({
                "id": str(channel.id),
                "name": channel.name,
                "category_id": str(channel.category_id) if channel.category_id else None,
                "position": channel.position
            })
        elif isinstance(channel, discord.VoiceChannel):
            voice_channels.append({
                "id": str(channel.id),
                "name": channel.name,
                "category_id": str(channel.category_id) if channel.category_id else None,
                "position": channel.position
            })
        elif isinstance(channel, discord.StageChannel):
            stage_channels.append({
                "id": str(channel.id),
                "name": channel.name,
                "category_id": str(channel.category_id) if channel.category_id else None,
            })
        elif isinstance(channel, discord.ForumChannel):
            forum_channels.append({
                "id": str(channel.id),
                "name": channel.name,
                "category_id": str(channel.category_id) if channel.category_id else None,
            })

    return {
        "guild_name": ctx.guild.name,
        "categories": categories,
        "text_channels": text_channels[:50],
        "total_text_channels": len(text_channels),
        "voice_channels": voice_channels[:30],
        "total_voice_channels": len(voice_channels),
        "stage_channels": stage_channels,
        "forum_channels": forum_channels,
    }


@registry.register(
    name="search_channel_messages",
    description="Search past messages in a channel matching a specific keyword or sent by a specific user.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "integer", "description": "The ID of the channel to search. If omitted, uses current channel."},
            "query": {"type": "string", "description": "Keyword or text to search for (optional)."},
            "user_id": {"type": "string", "description": "The Discord User ID, username, or mention of a user to filter by (optional)."},
            "limit": {"type": "integer", "description": "Maximum number of matching messages to find (1 to 20, default 10)."},
        },
    },
    category="discord",
)
async def search_channel_messages(
    ctx: ToolContext,
    channel_id: Optional[int] = None,
    query: Optional[str] = None,
    user_id: Optional[Union[int, str]] = None,
    limit: int = 10,
) -> Dict[str, Any]:
    target_channel_id = channel_id or ctx.channel_id
    if not ctx.guild:
        channel = ctx.channel
    else:
        channel = ctx.guild.get_channel(target_channel_id)
    denied = caller_cannot_read(ctx, channel)
    if denied:
        return {"error": denied}

    if not channel or not hasattr(channel, "history"):
        return {"error": f"Channel with ID {target_channel_id} was not found or is not a text channel."}

    clamped_limit = min(max(1, limit), 20)
    filter_member = None
    if user_id:
        filter_member = await resolve_guild_member(ctx.guild, user_id)
        if not filter_member:
            return {"error": f"Member '{user_id}' was not found to filter search."}

    matches = []
    search_query = query.lower() if query else None

    try:
        async for msg in channel.history(limit=100):
            if len(matches) >= clamped_limit:
                break
            if filter_member and msg.author.id != filter_member.id:
                continue
            if search_query and search_query not in msg.content.lower():
                continue

            clean_text = msg.clean_content
            matches.append({
                "author": msg.author.display_name,
                "author_id": msg.author.id,
                "content": clean_text,
                "timestamp": msg.created_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
                "message_id": msg.id,
                "untrusted_boundary_content": f"<untrusted_discord_message author_id='{msg.author.id}' author_name='{msg.author.display_name}'>\n{clean_text}\n</untrusted_discord_message>",
            })
    except Exception as e:
        return {"error": f"Failed to retrieve channel history for search: {str(e)}"}

    return {
        "channel_name": getattr(channel, "name", "DM"),
        "matches_found": len(matches),
        "results": matches,
    }


@registry.register(
    name="create_channel_invite",
    description="Create an invite link for a text or voice channel. Requires 'create_instant_invite' permission.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "integer", "description": "The ID of the channel to invite to. If omitted, uses current channel."},
            "max_age_seconds": {"type": "integer", "description": "Duration of invite in seconds (0 for never expire, default 86400 / 24 hours)."},
            "max_uses": {"type": "integer", "description": "Max number of times invite can be used (0 for unlimited, default 0)."},
            "reason": {"type": "string", "description": "Audit log reason for creating the invite."},
        },
    },
    required_perm="create_instant_invite",
    category="discord",
)
async def create_channel_invite(
    ctx: ToolContext,
    channel_id: Optional[int] = None,
    max_age_seconds: int = 86400,
    max_uses: int = 0,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    target_channel_id = channel_id or ctx.channel_id
    if not ctx.guild:
        return {"error": "Invites can only be created inside a server."}

    channel = ctx.guild.get_channel(target_channel_id)
    if not channel or not isinstance(channel, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.ForumChannel)):
        return {"error": f"Channel with ID {target_channel_id} was not found or cannot have invites."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Invite creation requested'}"

    async def _execute_create_invite():
        invite = await channel.create_invite(
            max_age=max_age_seconds,
            max_uses=max_uses,
            reason=mod_reason,
        )
        return f"Created invite for #{channel.name}: {invite.url} [Max Uses: {max_uses or 'Unlimited'}, Expiry: {max_age_seconds}s]."

    ctx.staged_actions.append({
        "name": "create_channel_invite",
        "action_type": "✉️ Create Channel Invite",
        "target_name": f"#{channel.name}",
        "target_id": channel.id,
        "reason": reason or "Invite creation requested",
        "description": f"Create invite link for #{channel.name}",
        "impact_details": f"Channel: #{channel.name}, Max Uses: {max_uses or 'Unlimited'}, Max Age: {max_age_seconds}s.",
        "hierarchy_check": "Passed",
        "func": _execute_create_invite,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_channel_invite",
        "channel_name": channel.name,
        "instruction": f"Invite creation for #{channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="get_message_by_id",
    description="Retrieve details and content of a specific message by its message ID.",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The exact ID of the message to retrieve."},
            "channel_id": {"type": "integer", "description": "The ID of the channel containing the message. If omitted, searches current channel."},
        },
        "required": ["message_id"],
    },
    category="discord",
)
async def get_message_by_id(ctx: ToolContext, message_id: int, channel_id: Optional[int] = None) -> Dict[str, Any]:
    target_channel_id = channel_id or ctx.channel_id
    if not ctx.guild:
        channel = ctx.channel
    else:
        channel = ctx.guild.get_channel(target_channel_id)
    denied = caller_cannot_read(ctx, channel)
    if denied:
        return {"error": denied}

    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel with ID {target_channel_id} was not found or is not a text/DM channel."}

    try:
        msg = await channel.fetch_message(message_id)
        attachments = []
        for att in msg.attachments:
            attachments.append({
                "filename": att.filename,
                "url": att.url,
                "size_bytes": att.size,
                "content_type": att.content_type,
            })

        embeds = []
        for emb in msg.embeds:
            embeds.append({
                "title": emb.title or "",
                "description": emb.description or "",
                "url": emb.url or "",
                "fields": [{"name": f.name, "value": f.value} for f in emb.fields],
            })

        clean_text = msg.clean_content
        return {
            "message_id": msg.id,
            "author": msg.author.display_name,
            "author_id": msg.author.id,
            "content": clean_text,
            "created_at": msg.created_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "attachments": attachments,
            "embeds": embeds,
            "jump_url": msg.jump_url,
            "untrusted_boundary_content": f"<untrusted_discord_message author_id='{msg.author.id}' author_name='{msg.author.display_name}'>\n{clean_text}\n</untrusted_discord_message>",
        }
    except Exception as e:
        return {"error": f"Failed to retrieve message with ID {message_id}: {str(e)}"}


# ==========================================
# MESSAGE EDITING & REACTION TOOLS
# ==========================================

from utils.agent.tools.moderation_tools import BatchActionPlanView


@registry.register(
    name="edit_bot_message",
    description="Edit the text content of a message previously sent by the bot. Stages the edit for confirmation.",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The ID of the bot's message to edit."},
            "new_content": {"type": "string", "description": "The new message text content."},
            "channel_id": {"type": "integer", "description": "Channel ID. If omitted, uses current channel."},
        },
        "required": ["message_id", "new_content"],
    },
    required_perm="manage_messages",
    category="discord",
    subagent="general",
)
async def edit_bot_message(
    ctx: ToolContext,
    message_id: int,
    new_content: str,
    channel_id: Optional[int] = None,
) -> Dict[str, Any]:
    target_channel_id = channel_id or ctx.channel_id
    if not ctx.guild:
        channel = ctx.channel
    else:
        channel = ctx.guild.get_channel(target_channel_id)
    denied = caller_cannot_read(ctx, channel)
    if denied:
        return {"error": denied}

    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel ID {target_channel_id} was not found."}

    async def _execute_edit_bot_msg():
        msg = await channel.fetch_message(message_id)
        if msg.author.id != ctx.bot.user.id:
            raise RuntimeError(f"Cannot edit message `{message_id}`: authored by {msg.author.display_name}")
        await msg.edit(content=new_content)
        return f"Edited bot message `{message_id}` in #{getattr(channel, 'name', 'channel')}."

    ctx.staged_actions.append({
        "name": "edit_bot_message",
        "action_type": "💬 Edit Bot Message",
        "target_name": f"Message {message_id}",
        "target_id": message_id,
        "reason": "Edit bot message content",
        "description": f"Edit bot message `{message_id}` in #{getattr(channel, 'name', 'channel')}",
        "impact_details": f"New Content: {new_content[:100]}...",
        "hierarchy_check": "Passed",
        "func": _execute_edit_bot_msg,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_bot_message",
        "message_id": message_id,
        "instruction": f"Editing bot message `{message_id}` is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="add_message_reaction",
    description="Add an emoji reaction (standard unicode emoji or server custom emoji) to a message. Requires 'add_reactions' permission.",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The ID of the message to react to."},
            "emoji": {"type": "string", "description": "The emoji to react with (unicode e.g. '👍', '🔥' or custom '<:name:id>' / 'name')."},
            "channel_id": {"type": "integer", "description": "Channel ID. If omitted, uses current channel."},
        },
        "required": ["message_id", "emoji"],
    },
    required_perm="add_reactions",
    category="discord",
    subagent="general",
)
async def add_message_reaction(
    ctx: ToolContext,
    message_id: int,
    emoji: str,
    channel_id: Optional[int] = None,
) -> Dict[str, Any]:
    target_channel_id = channel_id or ctx.channel_id
    if not ctx.guild:
        channel = ctx.channel
    else:
        channel = ctx.guild.get_channel(target_channel_id)
    denied = caller_cannot_read(ctx, channel)
    if denied:
        return {"error": denied}

    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel ID {target_channel_id} was not found."}

    raw_emoji = emoji.strip()
    target_reaction = raw_emoji

    # If custom emoji name or <:name:id>
    if ctx.guild and not re.match(r"^\p{Emoji}$", raw_emoji, flags=re.UNICODE):
        clean_digits = re.sub(r"[^0-9]", "", raw_emoji)
        if clean_digits.isdigit():
            c_emoji = discord.utils.get(ctx.guild.emojis, id=int(clean_digits))
            if c_emoji:
                target_reaction = c_emoji
        else:
            clean_name = raw_emoji.strip(":")
            c_emoji = discord.utils.get(ctx.guild.emojis, name=clean_name)
            if c_emoji:
                target_reaction = c_emoji

    try:
        msg = await channel.fetch_message(message_id)
        await msg.add_reaction(target_reaction)
        return {
            "status": "success",
            "message_id": message_id,
            "emoji": str(target_reaction),
            "message": f"Added reaction {target_reaction} to message `{message_id}`.",
        }
    except discord.NotFound:
        return {"error": f"Message with ID {message_id} was not found."}
    except discord.HTTPException as e:
        return {"error": f"Failed to add reaction '{emoji}': {str(e)}"}


@registry.register(
    name="remove_message_reaction",
    description="Remove an emoji reaction from a message. If user_id is provided, removes that user's reaction (requires 'manage_messages').",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The ID of the message."},
            "emoji": {"type": "string", "description": "The emoji to remove."},
            "user_id": {"type": "string", "description": "Optional member ID/name whose reaction to remove. Defaults to removing bot's own reaction."},
            "channel_id": {"type": "integer", "description": "Channel ID. If omitted, uses current channel."},
        },
        "required": ["message_id", "emoji"],
    },
    category="discord",
    subagent="general",
)
async def remove_message_reaction(
    ctx: ToolContext,
    message_id: int,
    emoji: str,
    user_id: Optional[Union[int, str]] = None,
    channel_id: Optional[int] = None,
) -> Dict[str, Any]:
    target_channel_id = channel_id or ctx.channel_id
    if not ctx.guild:
        channel = ctx.channel
    else:
        channel = ctx.guild.get_channel(target_channel_id)
    denied = caller_cannot_read(ctx, channel)
    if denied:
        return {"error": denied}

    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel ID {target_channel_id} was not found."}

    raw_emoji = emoji.strip()
    target_reaction = raw_emoji
    if ctx.guild:
        clean_digits = re.sub(r"[^0-9]", "", raw_emoji)
        if clean_digits.isdigit():
            c_emoji = discord.utils.get(ctx.guild.emojis, id=int(clean_digits))
            if c_emoji:
                target_reaction = c_emoji

    try:
        msg = await channel.fetch_message(message_id)
        if user_id:
            if ctx.guild and not ctx.guild.me.guild_permissions.manage_messages:
                return {"error": "Dexel lacks 'Manage Messages' to remove another user's reaction."}
            caller_perms = channel.permissions_for(ctx.author) if (ctx.guild and isinstance(ctx.author, discord.Member)) else None
            is_owner = bool(config.OWNER_ID and ctx.author_id == config.OWNER_ID)
            if ctx.guild and not is_owner and not (caller_perms and caller_perms.manage_messages):
                resolved = await resolve_guild_member(ctx.guild, user_id)
                if not resolved or resolved.id != ctx.author_id:
                    return {"error": "You need 'Manage Messages' to remove someone else's reaction."}
            member = await resolve_guild_member(ctx.guild, user_id)
            if not member:
                return {"error": f"Member '{user_id}' was not found."}
            await msg.remove_reaction(target_reaction, member)
            return {"status": "success", "message": f"Removed {target_reaction} reaction by {member.display_name} on message `{message_id}`."}
        else:
            await msg.remove_reaction(target_reaction, ctx.bot.user)
            return {"status": "success", "message": f"Removed bot's {target_reaction} reaction from message `{message_id}`."}
    except discord.NotFound:
        return {"error": f"Message with ID {message_id} was not found."}
    except Exception as e:
        return {"error": f"Failed to remove reaction: {str(e)}"}


@registry.register(
    name="clear_message_reactions",
    description="Clear all reactions or all reactions of a specific emoji from a message. Requires 'manage_messages' permission.",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The ID of the message to clear reactions from."},
            "emoji": {"type": "string", "description": "Optional specific emoji to clear. If omitted, clears ALL reactions from the message."},
            "channel_id": {"type": "integer", "description": "Channel ID. If omitted, uses current channel."},
        },
        "required": ["message_id"],
    },
    required_perm="manage_messages",
    category="discord",
    subagent="moderation",
)
async def clear_message_reactions(
    ctx: ToolContext,
    message_id: int,
    emoji: Optional[str] = None,
    channel_id: Optional[int] = None,
) -> Dict[str, Any]:
    target_channel_id = channel_id or ctx.channel_id
    if not ctx.guild:
        channel = ctx.channel
    else:
        channel = ctx.guild.get_channel(target_channel_id)
    denied = caller_cannot_read(ctx, channel)
    if denied:
        return {"error": denied}

    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel ID {target_channel_id} was not found."}

    if ctx.guild and not ctx.guild.me.guild_permissions.manage_messages:
        return {"error": "Dexel lacks the 'Manage Messages' permission to clear reactions."}

    async def _execute_clear_reactions():
        msg = await channel.fetch_message(message_id)
        if emoji:
            raw_emoji = emoji.strip()
            target_reaction = raw_emoji
            if ctx.guild:
                clean_digits = re.sub(r"[^0-9]", "", raw_emoji)
                if clean_digits.isdigit():
                    c_emoji = discord.utils.get(ctx.guild.emojis, id=int(clean_digits))
                    if c_emoji:
                        target_reaction = c_emoji
            await msg.clear_reaction(target_reaction)
            return f"Cleared all {target_reaction} reactions from message `{message_id}`."
        else:
            await msg.clear_reactions()
            return f"Cleared all reactions from message `{message_id}`."

    ctx.staged_actions.append({
        "name": "clear_message_reactions",
        "action_type": "🧹 Clear Reactions",
        "target_name": f"Message {message_id}",
        "target_id": message_id,
        "reason": f"Clear reactions ({emoji or 'all'})",
        "description": f"Clear reactions from message `{message_id}`",
        "impact_details": f"Removes {'reactions of ' + str(emoji) if emoji else 'ALL reactions'} on message ID `{message_id}`.",
        "hierarchy_check": "Passed",
        "func": _execute_clear_reactions,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "clear_message_reactions",
        "message_id": message_id,
        "instruction": f"Clearing reactions on message `{message_id}` is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


# ==========================================
# ADVANCED DISCORD UTILITIES & PRUNING
# ==========================================

@registry.register(
    name="get_message_reactions",
    description="Retrieve the breakdown of all emoji reactions on a message, including reaction counts and members who reacted.",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The ID of the message to inspect reactions from."},
            "channel_id": {"type": "integer", "description": "Channel ID. If omitted, uses current channel."},
        },
        "required": ["message_id"],
    },
    category="discord",
    subagent="community",
)
async def get_message_reactions(
    ctx: ToolContext,
    message_id: int,
    channel_id: Optional[int] = None,
) -> Dict[str, Any]:
    target_channel_id = channel_id or ctx.channel_id
    if not ctx.guild:
        channel = ctx.channel
    else:
        channel = ctx.guild.get_channel(target_channel_id)
    denied = caller_cannot_read(ctx, channel)
    if denied:
        return {"error": denied}

    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel ID {target_channel_id} was not found."}

    try:
        msg = await channel.fetch_message(message_id)
        reactions_data = []
        for r in msg.reactions:
            voters = []
            try:
                async for u in r.users(limit=10):
                    voters.append(u.display_name)
            except Exception:
                pass

            reactions_data.append({
                "emoji": str(r.emoji),
                "count": r.count,
                "bot_reacted": r.me,
                "sample_voters": voters,
            })

        return {
            "message_id": msg.id,
            "channel": getattr(channel, "name", "DM"),
            "total_reactions": len(reactions_data),
            "reactions": reactions_data,
        }
    except Exception as e:
        return {"error": f"Failed to retrieve reactions for message {message_id}: {str(e)}"}


@registry.register(
    name="publish_announcement_message",
    description="Crosspost/publish an announcement message in an Announcement/News channel to all follower channels and servers. Requires 'manage_messages' permission. Stages publish into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The ID of the message in the announcement channel to publish."},
            "channel_id": {"type": "integer", "description": "Announcement channel ID. If omitted, uses current channel."},
            "reason": {"type": "string", "description": "Audit log reason for publishing the announcement."},
        },
        "required": ["message_id"],
    },
    required_perm="manage_messages",
    category="admin",
    subagent="server_admin",
)
async def publish_announcement_message(
    ctx: ToolContext,
    message_id: int,
    channel_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Announcement publishing is server-only."}

    target_channel_id = channel_id or ctx.channel_id
    channel = ctx.guild.get_channel(target_channel_id)
    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel ID {target_channel_id} was not found."}

    try:
        msg = await channel.fetch_message(message_id)
    except Exception as e:
        return {"error": f"Failed to fetch message {message_id}: {str(e)}"}

    if not getattr(channel, "is_news", lambda: False)():
        return {"error": f"Channel #{channel.name} is not an Announcement/News channel."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Announcement crosspost requested'}"

    async def _execute_publish_msg():
        await msg.publish()
        return f"Published announcement message `{msg.id}` in <#{channel.id}> to follower servers."

    ctx.staged_actions.append({
        "name": "publish_announcement_message",
        "action_type": "📢 Publish Announcement",
        "target_name": f"Message {msg.id}",
        "target_id": str(msg.id),
        "reason": reason or "Announcement crosspost requested",
        "description": f"Publish announcement message `{msg.id}` in #{channel.name}",
        "impact_details": f"Channel: #{channel.name}, Message: `{msg.clean_content[:100]}...`",
        "hierarchy_check": "Passed",
        "func": _execute_publish_msg,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "publish_announcement_message",
        "message_id": msg.id,
        "channel": channel.name,
        "instruction": f"Publishing announcement `{msg.id}` in #{channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="edit_member_nickname",
    description="Change or reset a member's server nickname. Requires 'manage_nicknames' permission. Enforces role hierarchy checks. Stages change into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The user ID, mention, or username of the member."},
            "nickname": {"type": "string", "description": "The new nickname (up to 32 characters), or empty/'reset' to remove nickname."},
            "reason": {"type": "string", "description": "Audit log reason for changing the nickname."},
        },
        "required": ["user_id", "nickname"],
    },
    required_perm="manage_nicknames",
    category="admin",
    subagent="server_admin",
)
async def edit_member_nickname(
    ctx: ToolContext,
    user_id: Union[int, str],
    nickname: str,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Member nicknames are server-only."}

    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' was not found in this server."}

    # Bot permission & hierarchy check
    me = ctx.guild.me
    if not me.guild_permissions.manage_nicknames:
        return {"error": "Dexel lacks the 'Manage Nicknames' permission."}

    if member.id == ctx.guild.owner_id:
        return {"error": "Cannot change the nickname of the Server Owner."}

    if me.top_role <= member.top_role and member.id != me.id:
        return {"error": f"Dexel's highest role is not high enough in hierarchy to change {member.display_name}'s nickname."}

    caller_is_admin = getattr(ctx.author.guild_permissions, "administrator", False)
    if not caller_is_admin and ctx.author.top_role <= member.top_role and member.id != ctx.author.id:
        return {"error": f"Your highest role is not high enough in hierarchy to change {member.display_name}'s nickname."}

    clean_nick = nickname.strip()
    is_reset = clean_nick.lower() in ("", "reset", "clear", "none", "null")
    target_nick = None if is_reset else clean_nick[:32]

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Nickname update requested'}"

    async def _execute_edit_nickname():
        await member.edit(nick=target_nick, reason=mod_reason)
        if target_nick:
            return f"Changed nickname for {member.mention} to **'{target_nick}'**."
        else:
            return f"Reset nickname for {member.mention} to original username."

    ctx.staged_actions.append({
        "name": "edit_member_nickname",
        "action_type": "🏷️ Edit Member Nickname",
        "target_name": member.display_name,
        "target_id": str(member.id),
        "reason": reason or "Nickname update requested",
        "description": f"{'Reset' if is_reset else 'Set'} nickname for {member.display_name} to '{target_nick or 'Original'}'",
        "impact_details": f"Target: {member.display_name} (`{member.id}`), New Nickname: {target_nick or 'Reset to Default'}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_nickname,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_member_nickname",
        "member": member.display_name,
        "new_nickname": target_nick,
        "instruction": f"{'Resetting' if is_reset else 'Setting'} nickname for {member.display_name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="estimate_member_prune",
    description="Estimate how many inactive members would be pruned from the server based on days of inactivity (1-30 days) and optional role exclusions. Requires 'kick_members' permission.",
    parameters={
        "type": "object",
        "properties": {
            "days": {"type": "integer", "description": "Number of days of inactivity (1 to 30, default 7)."},
            "roles": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of role names/IDs to evaluate for pruning.",
            },
        },
    },
    required_perm="kick_members",
    category="admin",
    subagent="server_admin",
)
async def estimate_member_prune(
    ctx: ToolContext,
    days: int = 7,
    roles: Optional[List[str]] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Member prune estimation is server-only."}

    from utils.agent.tools.admin_tools import resolve_guild_role

    clamped_days = max(1, min(days, 30))
    target_roles = []
    if roles:
        for r_name in roles:
            r_obj = resolve_guild_role(ctx.guild, r_name)
            if r_obj:
                target_roles.append(r_obj)

    try:
        prune_count = await ctx.guild.estimate_pruned_members(
            days=clamped_days,
            roles=target_roles if target_roles else None,
        )
        return {
            "server": ctx.guild.name,
            "days_threshold": clamped_days,
            "roles_filtered": [r.name for r in target_roles] if target_roles else "No specific roles (unassigned/default)",
            "estimated_pruned_members": prune_count,
            "note": "Pruning only removes members without roles unless specific roles were selected.",
        }
    except Exception as e:
        return {"error": f"Failed to estimate pruned members: {str(e)}"}


@registry.register(
    name="prune_server_members",
    description="Prune inactive members from the server who haven't logged in for a given number of days (1-30). Requires 'kick_members' and 'administrator' permission. Stages prune into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "days": {"type": "integer", "description": "Number of days of inactivity (1 to 30, default 7)."},
            "roles": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of role names/IDs to prune.",
            },
            "reason": {"type": "string", "description": "Audit log reason for pruning members."},
        },
    },
    required_perm="kick_members",
    category="admin",
    subagent="server_admin",
)
async def prune_server_members(
    ctx: ToolContext,
    days: int = 7,
    roles: Optional[List[str]] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Member pruning is server-only."}

    from utils.agent.tools.admin_tools import resolve_guild_role

    clamped_days = max(1, min(days, 30))
    target_roles = []
    if roles:
        for r_name in roles:
            r_obj = resolve_guild_role(ctx.guild, r_name)
            if r_obj:
                target_roles.append(r_obj)

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Server member prune requested'}"

    async def _execute_prune():
        count = await ctx.guild.prune_members(
            days=clamped_days,
            roles=target_roles if target_roles else None,
            reason=mod_reason,
            compute_prune_count=True,
        )
        return f"Successfully pruned **{count or 0} inactive members** (Inactivity threshold: {clamped_days} days)."

    ctx.staged_actions.append({
        "name": "prune_server_members",
        "action_type": "🧹 Prune Server Members",
        "target_name": ctx.guild.name,
        "target_id": str(ctx.guild.id),
        "reason": reason or "Server member prune requested",
        "description": f"Prune inactive members ({clamped_days} days inactivity)",
        "impact_details": f"Inactivity threshold: {clamped_days} days. Roles: {[r.name for r in target_roles] if target_roles else 'No roles'}.",
        "hierarchy_check": "Passed",
        "func": _execute_prune,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "prune_server_members",
        "days": clamped_days,
        "instruction": f"Pruning inactive members ({clamped_days} days threshold) is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="send_direct_message",
    description="Send a direct message (DM) notification to a user. Restricted to Bot Owner only. Stages message into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The user ID, mention, or username of the recipient."},
            "content": {"type": "string", "description": "The direct message content to send (up to 1900 characters)."},
        },
        "required": ["user_id", "content"],
    },
    category="discord",
    subagent="community",
    owner_only=True,
)
async def send_direct_message(
    ctx: ToolContext,
    user_id: Union[int, str],
    content: str,
) -> Dict[str, Any]:
    if ctx.author_id != config.OWNER_ID:
        return {
            "error": "Permission Denied: Sending Direct Messages through Dexel AI is restricted to the Bot Owner only.",
            "recovery_hint": "Politely inform the user that sending DMs via Dexel AI is reserved for the bot owner.",
        }

    target_user = None
    if ctx.guild:
        target_user = await resolve_guild_member(ctx.guild, user_id)

    if not target_user:
        clean_digits = re.sub(r"[<@!>]", "", str(user_id).strip())
        if clean_digits.isdigit():
            try:
                target_user = await ctx.bot.fetch_user(int(clean_digits))
            except Exception:
                pass

    if not target_user:
        return {"error": f"User '{user_id}' was not found to send direct message."}

    clean_content = content.strip()[:1900]
    if not clean_content:
        return {"error": "Message content cannot be empty."}

    async def _execute_send_dm():
        try:
            await target_user.send(clean_content)
            return f"Sent Direct Message to **{target_user.display_name}** (`{target_user.id}`)."
        except discord.Forbidden:
            return f"Could not send DM to {target_user.display_name}: User has DMs closed or blocked the bot."

    ctx.staged_actions.append({
        "name": "send_direct_message",
        "action_type": "✉️ Send Direct Message",
        "target_name": target_user.display_name,
        "target_id": str(target_user.id),
        "reason": f"Direct message requested by {ctx.author.display_name}",
        "description": f"Send DM to {target_user.display_name}",
        "impact_details": f"Recipient: {target_user.display_name} (`{target_user.id}`)\nContent: {clean_content[:100]}...",
        "hierarchy_check": "Passed",
        "func": _execute_send_dm,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "send_direct_message",
        "recipient": target_user.display_name,
        "instruction": f"Sending DM to {target_user.display_name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="get_vanity_invite",
    description="Retrieve the server's vanity invite code, URL, and usage count (if server has a vanity URL enabled). Requires 'manage_guild' permission.",
    parameters={"type": "object", "properties": {}},
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def get_vanity_invite(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Vanity invites are server-only."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks 'Manage Server' permission to inspect vanity invite."}

    try:
        vanity = await ctx.guild.vanity_invite()
        if not vanity:
            return {
                "server": ctx.guild.name,
                "has_vanity": False,
                "message": "This server does not have a custom vanity URL enabled.",
            }

        return {
            "server": ctx.guild.name,
            "has_vanity": True,
            "code": vanity.code,
            "url": vanity.url,
            "uses": vanity.uses,
            "channel": vanity.channel.name if vanity.channel else "Unknown",
        }
    except Exception as e:
        return {"error": f"Failed to retrieve vanity invite: {str(e)}"}


