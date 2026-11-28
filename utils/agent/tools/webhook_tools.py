import aiohttp
from typing import Dict, Any, List, Optional, Union
import discord
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.agent.tools.moderation_tools import BatchActionPlanView


@registry.register(
    name="list_guild_invites",
    description="List all active invite links for the server with creator, uses, expiration, and target channels. Requires 'manage_guild' permission.",
    parameters={"type": "object", "properties": {}},
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def list_guild_invites(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Invites can only be viewed in a server."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks 'Manage Server' permission to inspect server invites."}

    try:
        invites = await ctx.guild.invites()
        invite_list = []
        for inv in invites:
            invite_list.append({
                "code": inv.code,
                "url": inv.url,
                "channel": inv.channel.name if inv.channel else "Unknown",
                "inviter": inv.inviter.display_name if inv.inviter else "Unknown",
                "uses": inv.uses,
                "max_uses": inv.max_uses,
                "max_age": inv.max_age,
                "temporary": inv.temporary,
                "created_at": inv.created_at.strftime("%Y-%m-%d %H:%M UTC") if inv.created_at else None,
            })

        return {
            "server": ctx.guild.name,
            "total_invites": len(invite_list),
            "invites": invite_list,
        }
    except Exception as e:
        return {"error": f"Failed to list guild invites: {str(e)}"}


@registry.register(
    name="delete_guild_invite",
    description="Delete/revoke an active server invite code. Requires 'manage_guild' permission. Stages revocation into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "The invite code or URL to revoke (e.g. 'discord.gg/abc' or 'abc')."},
            "reason": {"type": "string", "description": "Audit log reason for revoking the invite."},
        },
        "required": ["code"],
    },
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def delete_guild_invite(ctx: ToolContext, code: str, reason: Optional[str] = None) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Invites can only be revoked in a server."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks 'Manage Server' permission to revoke invites."}

    clean_code = code.strip().replace("https://discord.gg/", "").replace("discord.gg/", "")
    invites = await ctx.guild.invites()
    target_invite = next((inv for inv in invites if inv.code == clean_code), None)

    if not target_invite:
        return {"error": f"Invite code '{clean_code}' was not found in this server."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Invite revocation requested'}"

    async def _execute_delete_invite():
        await target_invite.delete(reason=mod_reason)
        return f"Revoked invite code **{target_invite.code}** for channel #{target_invite.channel.name if target_invite.channel else 'Unknown'}."

    ctx.staged_actions.append({
        "name": "delete_guild_invite",
        "action_type": "🗑️ Revoke Invite Code",
        "target_name": target_invite.code,
        "target_id": target_invite.code,
        "reason": reason or "Invite revocation requested",
        "description": f"Revoke invite '{target_invite.code}'",
        "impact_details": f"Channel: #{target_invite.channel.name if target_invite.channel else 'Unknown'}, Uses: {target_invite.uses}/{target_invite.max_uses or 'inf'}.",
        "hierarchy_check": "Passed",
        "func": _execute_delete_invite,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "delete_guild_invite",
        "code": target_invite.code,
        "instruction": f"Revocation of invite '{target_invite.code}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="list_channel_webhooks",
    description="List all webhooks created in a channel or across the server. Requires 'manage_webhooks' permission.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "integer", "description": "Optional channel ID to filter webhooks for a single channel."},
        },
    },
    required_perm="manage_webhooks",
    category="admin",
    subagent="server_admin",
)
async def list_channel_webhooks(ctx: ToolContext, channel_id: Optional[int] = None) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Webhooks are server-only."}

    if not ctx.guild.me.guild_permissions.manage_webhooks:
        return {"error": "Dexel lacks the 'Manage Webhooks' permission."}

    try:
        if channel_id:
            ch = ctx.guild.get_channel(channel_id)
            if not ch or not hasattr(ch, "webhooks"):
                return {"error": f"Channel with ID {channel_id} was not found or cannot have webhooks."}
            webhooks = await ch.webhooks()
        else:
            webhooks = await ctx.guild.webhooks()

        webhook_list = []
        for wh in webhooks:
            webhook_list.append({
                "id": wh.id,
                "name": wh.name,
                "channel": wh.channel.name if wh.channel else "Unknown",
                "channel_id": wh.channel.id if wh.channel else None,
                "creator": wh.user.display_name if wh.user else "Unknown",
                "url": wh.url,
            })

        return {
            "server": ctx.guild.name,
            "total_webhooks": len(webhook_list),
            "webhooks": webhook_list,
        }
    except Exception as e:
        return {"error": f"Failed to fetch webhooks: {str(e)}"}


@registry.register(
    name="create_webhook",
    description="Create a new webhook for a text channel. Requires 'manage_webhooks' permission. Stages creation into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The name for the new webhook."},
            "channel_id": {"type": "integer", "description": "The ID of the text channel. If omitted, uses current channel."},
            "reason": {"type": "string", "description": "Audit log reason for creating the webhook."},
        },
        "required": ["name"],
    },
    required_perm="manage_webhooks",
    category="admin",
    subagent="server_admin",
)
async def create_webhook(
    ctx: ToolContext,
    name: str,
    channel_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Webhooks are server-only."}

    if not ctx.guild.me.guild_permissions.manage_webhooks:
        return {"error": "Dexel lacks the 'Manage Webhooks' permission."}

    target_channel_id = channel_id or ctx.channel_id
    channel = ctx.guild.get_channel(target_channel_id)
    if not channel or not isinstance(channel, (discord.TextChannel, discord.VoiceChannel, discord.ForumChannel)):
        return {"error": f"Channel with ID {target_channel_id} cannot host webhooks."}

    clean_name = name.strip()
    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Webhook creation requested'}"

    async def _execute_create_webhook():
        wh = await channel.create_webhook(name=clean_name, reason=mod_reason)
        return f"Created Webhook **{wh.name}** (`{wh.id}`) in <#{channel.id}>. URL: {wh.url}"

    ctx.staged_actions.append({
        "name": "create_webhook",
        "action_type": "🔗 Create Webhook",
        "target_name": clean_name,
        "target_id": "New Webhook",
        "reason": reason or "Webhook creation requested",
        "description": f"Create webhook '{clean_name}' in #{channel.name}",
        "impact_details": f"Channel: #{channel.name} (<#{channel.id}>).",
        "hierarchy_check": "Passed",
        "func": _execute_create_webhook,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_webhook",
        "webhook_name": clean_name,
        "channel": channel.name,
        "instruction": f"Webhook '{clean_name}' creation is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="send_webhook_message",
    description="Send a message to a Discord channel via a webhook URL or webhook ID with custom username and avatar.",
    parameters={
        "type": "object",
        "properties": {
            "webhook_url": {"type": "string", "description": "The complete Discord webhook URL (e.g. 'https://discord.com/api/webhooks/...')."},
            "content": {"type": "string", "description": "The message body text to send."},
            "username": {"type": "string", "description": "Custom display username for the webhook message."},
            "avatar_url": {"type": "string", "description": "Optional custom avatar image URL for the message."},
        },
        "required": ["webhook_url", "content"],
    },
    required_perm="manage_webhooks",
    category="admin",
    subagent="server_admin",
)
async def send_webhook_message(
    ctx: ToolContext,
    webhook_url: str,
    content: str,
    username: Optional[str] = None,
    avatar_url: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Webhook messages can only be sent from a server."}
    url = webhook_url.strip()
    if not url.startswith("https://discord.com/api/webhooks/") and not url.startswith("https://discordapp.com/api/webhooks/"):
        return {"error": "Invalid Discord webhook URL format."}
    clean_content = (content or "").strip()[:2000]
    if not clean_content:
        return {"error": "The webhook message is empty."}
    clean_avatar = (avatar_url or "").strip() or None
    if clean_avatar:
        from utils.network import check_url_safe

        safe, reason = await check_url_safe(clean_avatar)
        if not safe or not clean_avatar.startswith("https://"):
            return {"error": f"That avatar URL can't be used: {reason or 'it must be an https link'}"}

    # Only webhooks of this server: a member must not be able to make Dexel post into other servers.
    try:
        async with aiohttp.ClientSession() as session:
            hook = await discord.Webhook.from_url(url, session=session).fetch()
    except Exception:
        return {"error": "That webhook doesn't exist or can't be read."}
    if getattr(hook, "guild_id", None) != ctx.guild.id:
        return {"error": "That webhook belongs to another server. Use a webhook from this server."}

    disp_username = (username or "Dexel AI Notification").strip()[:80] or "Dexel AI Notification"

    async def _execute_send_webhook():
        async with aiohttp.ClientSession() as session:
            webhook = discord.Webhook.from_url(url, session=session)
            await webhook.send(
                content=clean_content,
                username=disp_username,
                avatar_url=clean_avatar,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return f"Dispatched webhook message as **{disp_username}**."

    ctx.staged_actions.append({
        "name": "send_webhook_message",
        "action_type": "🔗 Send Webhook Message",
        "target_name": disp_username,
        "target_id": "Webhook",
        "required_perm": "manage_webhooks",
        "reason": "Send message via webhook",
        "description": f"Send webhook message as {disp_username}",
        "impact_details": f"Message Preview: {clean_content[:100]}...",
        "hierarchy_check": "Passed",
        "func": _execute_send_webhook,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "send_webhook_message",
        "username": disp_username,
        "instruction": f"Sending webhook message as '{disp_username}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="delete_webhook",
    description="Delete an existing webhook by its ID. Requires 'manage_webhooks' permission. Stages deletion into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "webhook_id": {"type": "integer", "description": "The ID of the webhook to delete."},
            "reason": {"type": "string", "description": "Audit log reason for deleting the webhook."},
        },
        "required": ["webhook_id"],
    },
    required_perm="manage_webhooks",
    category="admin",
    subagent="server_admin",
)
async def delete_webhook(
    ctx: ToolContext,
    webhook_id: int,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Webhooks are server-only."}

    if not ctx.guild.me.guild_permissions.manage_webhooks:
        return {"error": "Dexel lacks the 'Manage Webhooks' permission."}

    webhooks = await ctx.guild.webhooks()
    target_wh = next((wh for wh in webhooks if wh.id == webhook_id), None)
    if not target_wh:
        return {"error": f"Webhook with ID {webhook_id} was not found in this server."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Webhook deletion requested'}"

    async def _execute_delete_webhook():
        await target_wh.delete(reason=mod_reason)
        return f"Deleted webhook **{target_wh.name}** (`{target_wh.id}`)."

    ctx.staged_actions.append({
        "name": "delete_webhook",
        "action_type": "🗑️ Delete Webhook",
        "target_name": target_wh.name,
        "target_id": str(target_wh.id),
        "reason": reason or "Webhook deletion requested",
        "description": f"Delete webhook '{target_wh.name}'",
        "impact_details": f"Webhook ID: {target_wh.id}, Channel: #{target_wh.channel.name if target_wh.channel else 'Unknown'}.",
        "hierarchy_check": "Passed",
        "func": _execute_delete_webhook,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "delete_webhook",
        "webhook_name": target_wh.name,
        "webhook_id": target_wh.id,
        "instruction": f"Deletion of webhook '{target_wh.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }
