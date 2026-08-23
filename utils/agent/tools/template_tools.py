from typing import Dict, Any, List, Optional, Union
import discord
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.agent.tools.moderation_tools import BatchActionPlanView


# ==========================================
# GUILD SERVER TEMPLATES (discord.Template)
# ==========================================

@registry.register(
    name="list_guild_templates",
    description="List all server snapshot templates for the current server with their template codes, creator, usage count, and update timestamps. Requires 'manage_guild' permission.",
    parameters={"type": "object", "properties": {}},
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def list_guild_templates(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Server templates are server-only."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks 'Manage Server' permission to inspect server templates."}

    try:
        templates = await ctx.guild.templates()
        template_list = []
        for tmpl in templates:
            template_list.append({
                "code": tmpl.code,
                "name": tmpl.name,
                "description": tmpl.description or "",
                "usage_count": tmpl.usage_count,
                "creator": tmpl.creator.display_name if tmpl.creator else "Unknown",
                "creator_id": tmpl.creator.id if tmpl.creator else None,
                "created_at": tmpl.created_at.strftime("%Y-%m-%d %H:%M UTC") if tmpl.created_at else None,
                "updated_at": tmpl.updated_at.strftime("%Y-%m-%d %H:%M UTC") if tmpl.updated_at else None,
                "url": tmpl.url,
            })

        return {
            "server": ctx.guild.name,
            "total_templates": len(template_list),
            "templates": template_list,
        }
    except Exception as e:
        return {"error": f"Failed to list server templates: {str(e)}"}


@registry.register(
    name="create_guild_template",
    description="Create a snapshot server template of the current server structure (channels, categories, roles, permissions). Requires 'manage_guild' permission. Stages creation into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The name for the template (1-100 characters)."},
            "description": {"type": "string", "description": "Optional description for the template (up to 120 characters)."},
        },
        "required": ["name"],
    },
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def create_guild_template(
    ctx: ToolContext,
    name: str,
    description: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Templates can only be created for a server."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks 'Manage Server' permission to create templates."}

    clean_name = name.strip()[:100]
    clean_desc = (description or "").strip()[:120]
    if not clean_name:
        return {"error": "Template name cannot be empty."}

    async def _execute_create_template():
        tmpl = await ctx.guild.create_template(
            name=clean_name,
            description=clean_desc or None,
        )
        return f"Created server template **{tmpl.name}** (`{tmpl.code}`) [URL: {tmpl.url}]."

    ctx.staged_actions.append({
        "name": "create_guild_template",
        "action_type": "📋 Create Server Template",
        "target_name": clean_name,
        "target_id": "New Template",
        "reason": "Template snapshot creation requested",
        "description": f"Create server template '{clean_name}'",
        "impact_details": f"Template Name: {clean_name}, Description: {clean_desc or 'None'}.",
        "hierarchy_check": "Passed",
        "func": _execute_create_template,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_guild_template",
        "template_name": clean_name,
        "instruction": f"Creation of template '{clean_name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="sync_guild_template",
    description="Synchronize an existing server template to reflect the current server channels, roles, and settings. Requires 'manage_guild' permission. Stages sync into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "The template code or URL to synchronize."},
        },
        "required": ["code"],
    },
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def sync_guild_template(
    ctx: ToolContext,
    code: str,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Server templates are server-only."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks 'Manage Server' permission to sync templates."}

    clean_code = code.strip().replace("https://discord.new/", "").replace("discord.new/", "")
    templates = await ctx.guild.templates()
    target_tmpl = next((t for t in templates if t.code == clean_code), None)

    if not target_tmpl:
        return {"error": f"Template with code '{clean_code}' was not found in this server."}

    async def _execute_sync_template():
        synced = await target_tmpl.sync()
        return f"Synchronized server template **{synced.name}** (`{synced.code}`) to latest server state."

    ctx.staged_actions.append({
        "name": "sync_guild_template",
        "action_type": "🔄 Sync Server Template",
        "target_name": target_tmpl.name,
        "target_id": target_tmpl.code,
        "reason": "Template state synchronization requested",
        "description": f"Sync server template '{target_tmpl.name}' ({target_tmpl.code})",
        "impact_details": f"Template: {target_tmpl.name} (`{target_tmpl.code}`). Updates snapshot to match current server.",
        "hierarchy_check": "Passed",
        "func": _execute_sync_template,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "sync_guild_template",
        "template_name": target_tmpl.name,
        "code": target_tmpl.code,
        "instruction": f"Syncing template '{target_tmpl.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="delete_guild_template",
    description="Delete an existing server template by code. Requires 'manage_guild' permission. Stages deletion into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "The template code to delete."},
        },
        "required": ["code"],
    },
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def delete_guild_template(
    ctx: ToolContext,
    code: str,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Server templates are server-only."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks 'Manage Server' permission to delete templates."}

    clean_code = code.strip().replace("https://discord.new/", "").replace("discord.new/", "")
    templates = await ctx.guild.templates()
    target_tmpl = next((t for t in templates if t.code == clean_code), None)

    if not target_tmpl:
        return {"error": f"Template with code '{clean_code}' was not found in this server."}

    async def _execute_delete_template():
        await target_tmpl.delete()
        return f"Deleted server template **{target_tmpl.name}** (`{target_tmpl.code}`)."

    ctx.staged_actions.append({
        "name": "delete_guild_template",
        "action_type": "🗑️ Delete Server Template",
        "target_name": target_tmpl.name,
        "target_id": target_tmpl.code,
        "reason": "Template deletion requested",
        "description": f"Delete template '{target_tmpl.name}' ({target_tmpl.code})",
        "impact_details": f"Template Code: {target_tmpl.code}, Uses: {target_tmpl.usage_count}.",
        "hierarchy_check": "Passed",
        "func": _execute_delete_template,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "delete_guild_template",
        "template_name": target_tmpl.name,
        "code": target_tmpl.code,
        "instruction": f"Deletion of template '{target_tmpl.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


# ==========================================
# GUILD INTEGRATIONS & WIDGETS
# ==========================================

@registry.register(
    name="list_guild_integrations",
    description="List all active third-party integrations (Twitch, YouTube, external applications, bots) linked to the server. Requires 'manage_guild' permission.",
    parameters={"type": "object", "properties": {}},
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def list_guild_integrations(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Integrations are server-only."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks 'Manage Server' permission to inspect integrations."}

    try:
        integrations = await ctx.guild.integrations()
        integration_list = []
        for integ in integrations:
            integration_list.append({
                "id": integ.id,
                "name": integ.name,
                "type": getattr(integ, "type", "custom"),
                "enabled": getattr(integ, "enabled", True),
                "account_name": getattr(integ.account, "name", "None") if getattr(integ, "account", None) else "None",
                "role_name": integ.role.name if getattr(integ, "role", None) else None,
                "synced_at": integ.synced_at.strftime("%Y-%m-%d %H:%M UTC") if getattr(integ, "synced_at", None) else None,
            })

        return {
            "server": ctx.guild.name,
            "total_integrations": len(integration_list),
            "integrations": integration_list,
        }
    except Exception as e:
        return {"error": f"Failed to list guild integrations: {str(e)}"}


@registry.register(
    name="get_guild_widget",
    description="Retrieve the server widget settings (enabled status, widget target channel, and instant invite URL). Requires 'manage_guild' permission.",
    parameters={"type": "object", "properties": {}},
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def get_guild_widget(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Server widget is server-only."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks 'Manage Server' permission to inspect widget settings."}

    try:
        widget = await ctx.guild.widget()
        return {
            "server": ctx.guild.name,
            "widget_id": widget.id,
            "widget_name": widget.name,
            "is_enabled": getattr(ctx.guild, "widget_enabled", True),
            "channel": widget.channel.name if widget.channel else "None",
            "channel_id": widget.channel.id if widget.channel else None,
            "invite_url": widget.invite_url,
            "online_members_count": len(widget.members) if widget.members else 0,
        }
    except discord.Forbidden:
        return {
            "server": ctx.guild.name,
            "is_enabled": getattr(ctx.guild, "widget_enabled", False),
            "message": "Widget is disabled or bot lacks access.",
        }
    except Exception as e:
        return {"error": f"Failed to retrieve guild widget: {str(e)}"}


@registry.register(
    name="edit_guild_widget",
    description="Enable or disable the server widget and optionally change the widget invite channel. Requires 'manage_guild' permission. Stages edit into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "enabled": {"type": "boolean", "description": "Whether the server widget is enabled or disabled."},
            "channel_id": {"type": "integer", "description": "Optional channel ID to set as the widget channel (or None to clear)."},
            "reason": {"type": "string", "description": "Audit log reason for modifying the widget settings."},
        },
        "required": ["enabled"],
    },
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def edit_guild_widget(
    ctx: ToolContext,
    enabled: bool,
    channel_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Server widget is server-only."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks 'Manage Server' permission to edit widget settings."}

    target_channel = None
    if channel_id:
        target_channel = ctx.guild.get_channel(channel_id)
        if not target_channel:
            return {"error": f"Channel ID {channel_id} was not found in this server."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Widget settings edit requested'}"

    async def _execute_edit_widget():
        await ctx.guild.edit_widget(
            enabled=enabled,
            channel=target_channel,
            reason=mod_reason,
        )
        ch_str = f"#{target_channel.name}" if target_channel else "None"
        return f"Updated Server Widget [Enabled: {enabled}, Channel: {ch_str}]."

    ctx.staged_actions.append({
        "name": "edit_guild_widget",
        "action_type": "⚙️ Edit Server Widget",
        "target_name": ctx.guild.name,
        "target_id": str(ctx.guild.id),
        "reason": reason or "Widget settings edit requested",
        "description": f"Set widget enabled={enabled}, channel={target_channel.name if target_channel else 'None'}",
        "impact_details": f"Enabled: {enabled}, Target Channel: {target_channel.name if target_channel else 'None'}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_widget,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_guild_widget",
        "enabled": enabled,
        "channel": target_channel.name if target_channel else "None",
        "instruction": f"Updating widget settings (Enabled: {enabled}) is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }
