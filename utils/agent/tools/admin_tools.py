import aiohttp
import re
import datetime
from typing import Dict, Any, List, Optional, Union
import discord
from config import config
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.agent.tools.discord_tools import resolve_guild_member
from utils.agent.tools.moderation_tools import BatchActionPlanView


def parse_color(color_val: Optional[Union[str, int]]) -> discord.Color:
    """Parses color strings, hex codes, or standard names into discord.Color."""
    if not color_val:
        return discord.Color.blurple()

    if isinstance(color_val, int):
        return discord.Color(color_val)

    s = str(color_val).strip().lower()
    named_colors = {
        "blurple": discord.Color.blurple(),
        "purple": discord.Color.purple(),
        "blue": discord.Color.blue(),
        "green": discord.Color.green(),
        "red": discord.Color.red(),
        "gold": discord.Color.gold(),
        "orange": discord.Color.orange(),
        "teal": discord.Color.teal(),
        "dark_teal": discord.Color.dark_teal(),
        "magenta": discord.Color.magenta(),
    }
    if s in named_colors:
        return named_colors[s]

    clean_hex = re.sub(r"[#0x]", "", s)
    if len(clean_hex) in (3, 6):
        try:
            if len(clean_hex) == 3:
                clean_hex = "".join(c * 2 for c in clean_hex)
            return discord.Color(int(clean_hex, 16))
        except ValueError:
            pass

    return discord.Color.blurple()


def parse_permissions(perms_val: Optional[Union[List[str], str]]) -> discord.Permissions:
    """Parses a list of permission names or a comma-separated string into a discord.Permissions object."""
    perms = discord.Permissions.none()
    if not perms_val:
        return perms
    if isinstance(perms_val, str):
        perms_list = [p.strip() for p in perms_val.split(",")]
    else:
        perms_list = perms_val

    for p_name in perms_list:
        p_name = p_name.strip().lower()
        if p_name in ("admin", "administrator"):
            perms.administrator = True
        elif hasattr(perms, p_name):
            setattr(perms, p_name, True)
        else:
            normalized = p_name.replace(" ", "_").replace("-", "_")
            if hasattr(perms, normalized):
                setattr(perms, normalized, True)
    return perms


def caller_cannot_grant(ctx: ToolContext, perms: discord.Permissions, channel: Any = None) -> Optional[str]:
    """Why the caller may not hand out these permissions (None when they may).

    Dexel acts with its own rights, so without this a member with Manage Roles could have Dexel create an
    Administrator role and give it to themselves. Members may only grant permissions they hold (in the
    channel, for overwrites); the server owner, Administrators and the bot owner are not limited."""
    author = ctx.author
    guild = ctx.guild
    if guild is None or getattr(author, "id", None) in (guild.owner_id, config.OWNER_ID or -1):
        return None
    caller_perms = getattr(author, "guild_permissions", None)
    if caller_perms is None:
        return "I can't check your permissions right now."
    if caller_perms.administrator:
        return None
    held = channel.permissions_for(author) if channel is not None and hasattr(channel, "permissions_for") else caller_perms
    missing = [name for name, value in perms if value and not getattr(held, name, False)]
    if missing:
        return f"You can't grant permissions you don't have yourself: {', '.join(missing)}."
    return None


def get_permissions_list(perms: discord.Permissions) -> List[str]:
    """Returns a list of active permission names from a discord.Permissions object."""
    active = []
    for name, value in perms:
        if value:
            active.append(name)
    return active


def resolve_guild_role(
    guild: Optional[discord.Guild],
    role_id_or_name: Union[int, str],
) -> Optional[discord.Role]:
    """Resolves a role by ID, mention, or exact/fuzzy name."""
    if not guild or role_id_or_name is None:
        return None

    if isinstance(role_id_or_name, int):
        return guild.get_role(role_id_or_name)

    s = str(role_id_or_name).strip()
    clean_digits = re.sub(r"[<@&>]", "", s)
    if clean_digits.isdigit():
        role = guild.get_role(int(clean_digits))
        if role:
            return role

    q_lower = s.lower().lstrip("@")
    for r in guild.roles:
        if r.name.lower() == q_lower:
            return r

    for r in guild.roles:
        if q_lower in r.name.lower() and not r.is_default():
            return r

    return None


def resolve_guild_channel(
    guild: Optional[discord.Guild],
    channel_id_or_name: Union[int, str],
) -> Optional[discord.abc.GuildChannel]:
    """Resolves a channel or category by ID, mention, or name."""
    if not guild or channel_id_or_name is None:
        return None

    if isinstance(channel_id_or_name, int):
        return guild.get_channel(channel_id_or_name)

    s = str(channel_id_or_name).strip()
    clean_digits = re.sub(r"[<#>]", "", s)
    if clean_digits.isdigit():
        ch = guild.get_channel(int(clean_digits))
        if ch:
            return ch

    q_lower = s.lower().lstrip("#")
    for ch in guild.channels:
        if ch.name.lower() == q_lower:
            return ch

    for ch in guild.channels:
        if q_lower in ch.name.lower():
            return ch

    return None


# ==========================================
# 1. ROLE MANAGEMENT TOOLS
# ==========================================

@registry.register(
    name="create_role",
    description="Create a new server role with custom name, color, permissions, hoist status, and mentionable setting. Requires 'manage_roles' permission. Stages the role creation into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The name of the new role."},
            "color": {"type": "string", "description": "Hex color code (e.g. '#FF5500', '0x3498db') or name (e.g. 'purple', 'gold')."},
            "permissions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of permission names to grant to the role (e.g. ['administrator', 'manage_channels', 'kick_members', 'ban_members', 'manage_roles'])."
            },
            "hoist": {"type": "boolean", "description": "Whether to display this role separately in the member list (default false)."},
            "mentionable": {"type": "boolean", "description": "Whether this role can be mentioned by anyone (default false)."},
            "reason": {"type": "string", "description": "Audit log reason for creating the role."},
        },
        "required": ["name"],
    },
    required_perm="manage_roles",
    category="admin",
    subagent="server_admin",
)
async def create_role(
    ctx: ToolContext,
    name: str,
    color: Optional[str] = None,
    permissions: Optional[List[str]] = None,
    hoist: bool = False,
    mentionable: bool = False,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Role management can only be performed in a server."}

    parsed_col = parse_color(color) if color else discord.Color.default()
    parsed_perms = parse_permissions(permissions)
    denied = caller_cannot_grant(ctx, parsed_perms)
    if denied:
        return {"error": denied}
    active_perms = get_permissions_list(parsed_perms)
    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Role creation requested'}"
    clean_name = name.strip()

    async def _execute_create_role():
        new_role = await ctx.guild.create_role(
            name=clean_name,
            color=parsed_col,
            permissions=parsed_perms,
            hoist=hoist,
            mentionable=mentionable,
            reason=mod_reason,
        )
        return {
            "result_str": f"Created role **{new_role.name}** (<@&{new_role.id}>) [Color: {new_role.color}, Hoist: {new_role.hoist}, Permissions: {', '.join(get_permissions_list(parsed_perms)) or 'None'}].",
            "entity_type": "role",
            "entity_id": new_role.id,
            "entity_name": new_role.name,
            "description": f"Create role @{new_role.name}",
            "rollback_func": lambda: new_role.delete(reason="Action plan rollback by admin"),
        }

    ctx.staged_actions.append({
        "name": "create_role",
        "action_type": "🏷️ Create Server Role",
        "target_name": f"@{clean_name}",
        "target_id": "New Role",
        "reason": reason or "Role creation requested",
        "description": f"Create role '{clean_name}'",
        "impact_details": f"Color: {str(parsed_col)}, Hoisted: {hoist}, Mentionable: {mentionable}, Permissions: {', '.join(active_perms) or 'None'}.",
        "hierarchy_check": "Passed",
        "func": _execute_create_role,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_role",
        "role_name": clean_name,
        "color": str(parsed_col),
        "permissions": active_perms,
        "instruction": f"Role creation for '{clean_name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="delete_role",
    description="Delete an existing server role by name, mention, or ID. Requires 'manage_roles' permission. Stages the deletion with Dry-Run impact analysis for confirmation.",
    parameters={
        "type": "object",
        "properties": {
            "role_id": {"type": "string", "description": "The name, mention, or ID of the role to delete."},
            "reason": {"type": "string", "description": "Reason for deleting the role."},
        },
        "required": ["role_id"],
    },
    required_perm="manage_roles",
    category="admin",
    subagent="server_admin",
)
async def delete_role(ctx: ToolContext, role_id: Union[int, str], reason: Optional[str] = None) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Role management can only be performed in a server."}

    role = resolve_guild_role(ctx.guild, role_id)
    if not role:
        return {"error": f"Role '{role_id}' not found in this server."}

    if role.is_default():
        return {"error": "Cannot delete the @everyone role."}

    if role.managed:
        return {"error": f"Cannot delete managed role '{role.name}' (integrated with a bot or application)."}

    # Hierarchy validation
    if role >= ctx.guild.me.top_role:
        return {"error": f"Cannot delete role '{role.name}': It is higher than or equal to Dexel's highest role."}

    if ctx.author != ctx.guild.owner and role >= getattr(ctx.author, "top_role", role):
        return {"error": f"Cannot delete role '{role.name}': It is higher than or equal to your highest role."}

    from utils.members import ensure_chunked

    await ensure_chunked(ctx.guild)
    member_count = len(role.members)  # cache-ok: after ensure_chunked
    mod_reason = reason or f"Role deletion requested via Dexel AI by {ctx.author.display_name}"

    async def _execute_delete_role():
        role_name = role.name
        role_id_val = role.id
        await role.delete(reason=f"Dexel AI by {ctx.author.display_name}: {mod_reason}")
        return f"Deleted role **{role_name}** (`{role_id_val}`). Removed from {member_count} member(s)."

    ctx.staged_actions.append({
        "name": "delete_role",
        "action_type": "🗑️ Delete Server Role",
        "target_name": role.name,
        "target_id": role.id,
        "reason": mod_reason,
        "description": f"Delete role '{role.name}' ({role.id})",
        "impact_details": f"Role will be permanently deleted and stripped from {member_count} member(s).",
        "hierarchy_check": "Passed (Lower than bot and caller top roles)",
        "func": _execute_delete_role,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "delete_role",
        "role_name": role.name,
        "role_id": role.id,
        "members_affected": member_count,
        "reason": mod_reason,
        "instruction": f"Role deletion for '{role.name}' affecting {member_count} members is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="edit_role",
    description="Modify settings of an existing server role (name, color, permissions, hoist, mentionable). Requires 'manage_roles' permission. Stages the edit into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "role_id": {"type": "string", "description": "The role name, mention, or ID to edit."},
            "name": {"type": "string", "description": "New role name (optional)."},
            "color": {"type": "string", "description": "New hex color code or name (optional)."},
            "permissions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "New list of permission names for the role (replaces current permissions) (optional)."
            },
            "hoist": {"type": "boolean", "description": "New hoist status (optional)."},
            "mentionable": {"type": "boolean", "description": "New mentionable status (optional)."},
            "reason": {"type": "string", "description": "Audit log reason for modifying the role."},
        },
        "required": ["role_id"],
    },
    required_perm="manage_roles",
    category="admin",
    subagent="server_admin",
)
async def edit_role(
    ctx: ToolContext,
    role_id: Union[int, str],
    name: Optional[str] = None,
    color: Optional[str] = None,
    permissions: Optional[List[str]] = None,
    hoist: Optional[bool] = None,
    mentionable: Optional[bool] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Role management can only be performed in a server."}

    role = resolve_guild_role(ctx.guild, role_id)
    if not role:
        return {"error": f"Role '{role_id}' was not found in this server."}

    if role >= ctx.guild.me.top_role:
        return {"error": f"Cannot edit role '{role.name}': It is higher than or equal to Dexel's highest role."}

    if ctx.author != ctx.guild.owner and role >= getattr(ctx.author, "top_role", role):
        return {"error": f"Cannot edit role '{role.name}': It is higher than or equal to your highest role."}

    edit_kwargs = {"reason": f"Dexel AI by {ctx.author.display_name}: {reason or 'Role modified'}"}
    changes = []
    if name is not None:
        edit_kwargs["name"] = name.strip()
        changes.append(f"Name: '{name.strip()}'")
    if color is not None:
        parsed_col = parse_color(color)
        edit_kwargs["color"] = parsed_col
        changes.append(f"Color: {str(parsed_col)}")
    if permissions is not None:
        parsed_perms = parse_permissions(permissions)
        denied = caller_cannot_grant(ctx, parsed_perms)
        if denied:
            return {"error": denied}
        edit_kwargs["permissions"] = parsed_perms
        active_perms = get_permissions_list(parsed_perms)
        changes.append(f"Permissions: {', '.join(active_perms) or 'None'}")
    if hoist is not None:
        edit_kwargs["hoist"] = hoist
        changes.append(f"Hoist: {hoist}")
    if mentionable is not None:
        edit_kwargs["mentionable"] = mentionable
        changes.append(f"Mentionable: {mentionable}")

    if not changes:
        return {"status": "info", "message": f"No modifications specified for role **{role.name}**."}

    async def _execute_edit_role():
        await role.edit(**edit_kwargs)
        return f"Updated settings for role **{role.name}** (<@&{role.id}>) [{', '.join(changes)}]."

    ctx.staged_actions.append({
        "name": "edit_role",
        "action_type": "✏️ Edit Server Role",
        "target_name": f"@{role.name}",
        "target_id": role.id,
        "reason": reason or "Role settings edit requested",
        "description": f"Edit role '{role.name}' ({', '.join(changes)})",
        "impact_details": f"Updating role properties: {', '.join(changes)}.",
        "hierarchy_check": "Passed (Lower than bot and caller top roles)",
        "func": _execute_edit_role,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_role",
        "role_name": role.name,
        "changes": changes,
        "instruction": f"Role update for '{role.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="assign_role",
    description="Assign a server role to a member by user ID/name and role name/ID. Requires 'manage_roles' permission. Stages the assignment into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The Discord User ID, username, or mention of the member."},
            "role_id": {"type": "string", "description": "The role name, mention, or ID to assign."},
            "reason": {"type": "string", "description": "Audit log reason for assigning the role."},
        },
        "required": ["user_id", "role_id"],
    },
    required_perm="manage_roles",
    category="admin",
    subagent="server_admin",
)
async def assign_role(
    ctx: ToolContext,
    user_id: Union[int, str],
    role_id: Union[int, str],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Role management can only be performed in a server."}

    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' was not found in this server."}

    role = resolve_guild_role(ctx.guild, role_id)
    role_staged = False
    if not role:
        # Check if we have staged creating this role in the current session
        for action in ctx.staged_actions:
            if action.get("name") == "create_role" and action.get("target_name", "").lstrip("@").lower() == str(role_id).lower():
                role_staged = True
                break

        if not role_staged:
            return {"error": f"Role '{role_id}' was not found in this server."}

    if role and role in member.roles:
        return {"status": "info", "message": f"{member.display_name} already has the **{role.name}** role."}

    if role and role >= ctx.guild.me.top_role:
        return {"error": f"Cannot assign role '{role.name}': It is higher than or equal to Dexel's highest role."}

    if role and ctx.author != ctx.guild.owner and role >= getattr(ctx.author, "top_role", role):
        return {"error": f"Cannot assign role '{role.name}': It is higher than or equal to your highest role."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Role assigned'}"

    async def _execute_assign_role():
        nonlocal role
        if not role:
            role = resolve_guild_role(ctx.guild, role_id)
        if not role:
            raise ValueError(f"Role '{role_id}' could not be resolved at execution time.")

        # Additional runtime checks now that role object is resolved
        if role >= ctx.guild.me.top_role:
            raise PermissionError(f"Cannot assign role '{role.name}': It is higher than or equal to Dexel's highest role.")
        if ctx.author != ctx.guild.owner and role >= getattr(ctx.author, "top_role", role):
            raise PermissionError(f"Cannot assign role '{role.name}': It is higher than or equal to your highest role.")

        await member.add_roles(role, reason=mod_reason)
        return f"Assigned role **{role.name}** to **{member.display_name}** (`{member.id}`)."

    role_name_display = role.name if role else str(role_id)
    ctx.staged_actions.append({
        "name": "assign_role",
        "action_type": "➕ Assign Server Role",
        "target_name": member.display_name,
        "target_id": member.id,
        "reason": reason or "Role assignment requested",
        "description": f"Assign role '{role_name_display}' to {member.display_name}",
        "impact_details": f"Member will receive **{role_name_display}** and its permissions.",
        "hierarchy_check": "Passed (Lower than Dexel Bot top role)" if role else "Pending (Role creation staged)",
        "func": _execute_assign_role,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "assign_role",
        "target": member.display_name,
        "role": role_name_display,
        "instruction": f"Role assignment for {member.display_name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="remove_role",
    description="Remove a server role from a member by user ID/name and role name/ID. Requires 'manage_roles' permission. Stages the role removal into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The Discord User ID, username, or mention of the member."},
            "role_id": {"type": "string", "description": "The role name, mention, or ID to remove."},
            "reason": {"type": "string", "description": "Audit log reason for removing the role."},
        },
        "required": ["user_id", "role_id"],
    },
    required_perm="manage_roles",
    category="admin",
    subagent="server_admin",
)
async def remove_role(
    ctx: ToolContext,
    user_id: Union[int, str],
    role_id: Union[int, str],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Role management can only be performed in a server."}

    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' was not found in this server."}

    role = resolve_guild_role(ctx.guild, role_id)
    if not role:
        return {"error": f"Role '{role_id}' was not found in this server."}

    if role not in member.roles:
        return {"status": "info", "message": f"{member.display_name} does not have the **{role.name}** role."}

    if role >= ctx.guild.me.top_role:
        return {"error": f"Cannot remove role '{role.name}': It is higher than or equal to Dexel's highest role."}

    if ctx.author != ctx.guild.owner and role >= getattr(ctx.author, "top_role", role):
        return {"error": f"Cannot remove role '{role.name}': It is higher than or equal to your highest role."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Role removed'}"

    async def _execute_remove_role():
        await member.remove_roles(role, reason=mod_reason)
        return f"Removed role **{role.name}** from **{member.display_name}** (`{member.id}`)."

    ctx.staged_actions.append({
        "name": "remove_role",
        "action_type": "➖ Remove Server Role",
        "target_name": member.display_name,
        "target_id": member.id,
        "reason": reason or "Role removal requested",
        "description": f"Remove role '{role.name}' from {member.display_name}",
        "impact_details": f"Role **{role.name}** will be stripped from member.",
        "hierarchy_check": "Passed (Lower than Dexel Bot top role)",
        "func": _execute_remove_role,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "remove_role",
        "target": member.display_name,
        "role": role.name,
        "instruction": f"Role removal for {member.display_name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="get_role_info",
    description="Retrieve detailed settings and permissions for a specific server role by name, mention, or ID.",
    parameters={
        "type": "object",
        "properties": {
            "role_id": {"type": "string", "description": "The name, mention, or ID of the role to inspect."},
        },
        "required": ["role_id"],
    },
    category="admin",
    subagent="server_admin",
)
async def get_role_info(ctx: ToolContext, role_id: Union[int, str]) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Role information is only available in servers."}

    role = resolve_guild_role(ctx.guild, role_id)
    if not role:
        return {"error": f"Role '{role_id}' was not found in this server."}

    from utils.members import ensure_chunked

    await ensure_chunked(ctx.guild)
    active_perms = get_permissions_list(role.permissions)
    return {
        "id": role.id,
        "name": role.name,
        "color": str(role.color),
        "hoist": role.hoist,
        "mentionable": role.mentionable,
        "position": role.position,
        "members_count": len(role.members),  # cache-ok: after ensure_chunked
        "is_managed": role.managed,
        "permissions": active_perms,
    }


@registry.register(
    name="list_server_roles",
    description="List all roles in the server with IDs, member counts, colors, positions, and hoist status.",
    parameters={
        "type": "object",
        "properties": {},
    },
    category="admin",
    subagent="server_admin",
)
async def list_server_roles(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Role listing is only available in servers."}

    from utils.members import ensure_chunked

    await ensure_chunked(ctx.guild)
    roles_data = []
    for r in sorted(ctx.guild.roles, key=lambda x: x.position, reverse=True):
        if r.is_default():
            continue
        roles_data.append({
            "id": r.id,
            "name": r.name,
            "members_count": len(r.members),  # cache-ok: after ensure_chunked
            "color": str(r.color),
            "hoist": r.hoist,
            "mentionable": r.mentionable,
            "position": r.position,
            "is_managed": r.managed,
        })

    return {
        "server_name": ctx.guild.name,
        "total_roles": len(roles_data),
        "roles": roles_data[:30],
    }


@registry.register(
    name="get_role_members",
    description="List members who currently possess a given server role by role name or ID.",
    parameters={
        "type": "object",
        "properties": {
            "role_id": {"type": "string", "description": "The role name, mention, or ID to inspect."},
            "limit": {"type": "integer", "description": "Maximum number of members to return (default 20, max 50)."},
        },
        "required": ["role_id"],
    },
    category="admin",
    subagent="server_admin",
)
async def get_role_members(ctx: ToolContext, role_id: Union[int, str], limit: int = 20) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Role member listing is only available in servers."}

    role = resolve_guild_role(ctx.guild, role_id)
    if not role:
        return {"error": f"Role '{role_id}' was not found in this server."}

    from utils.members import ensure_chunked

    await ensure_chunked(ctx.guild)
    clamped_limit = min(max(1, limit), 50)
    members_list = [
        {"id": m.id, "display_name": m.display_name, "username": m.name}
        for m in role.members[:clamped_limit]  # cache-ok: after ensure_chunked
    ]

    return {
        "role_name": role.name,
        "role_id": role.id,
        "total_members": len(role.members),  # cache-ok: after ensure_chunked
        "members": members_list,
    }


# ==========================================
# 2. CHANNEL & CATEGORY MANAGEMENT TOOLS
# ==========================================

@registry.register(
    name="create_text_channel",
    description="Create a new text channel in the server with optional category, topic, and slowmode. Requires 'manage_channels' permission. Stages the channel creation into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the text channel (e.g. 'general-chat', 'bot-commands')."},
            "category": {"type": "string", "description": "Category name or ID where channel should be placed (optional)."},
            "topic": {"type": "string", "description": "Channel topic / description (optional)."},
            "slowmode": {"type": "integer", "description": "Slowmode delay in seconds (0 to 21600, default 0)."},
            "reason": {"type": "string", "description": "Audit log reason for creating the channel."},
        },
        "required": ["name"],
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def create_text_channel(
    ctx: ToolContext,
    name: str,
    category: Optional[Union[int, str]] = None,
    topic: Optional[str] = None,
    slowmode: int = 0,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Channel management can only be performed in a server."}

    clean_name = name.strip().lower().replace(" ", "-")
    cat_obj = None
    cat_staged = False
    if category:
        cat_channel = resolve_guild_channel(ctx.guild, category)
        if isinstance(cat_channel, discord.CategoryChannel):
            cat_obj = cat_channel
        else:
            for action in ctx.staged_actions:
                if action.get("name") == "create_category" and action.get("target_name", "").lower() == str(category).lower():
                    cat_staged = True
                    break

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Channel created'}"

    async def _execute_create_text_channel():
        nonlocal cat_obj
        if not cat_obj and category:
            resolved = resolve_guild_channel(ctx.guild, category)
            if isinstance(resolved, discord.CategoryChannel):
                cat_obj = resolved
        
        new_ch = await ctx.guild.create_text_channel(
            name=clean_name,
            category=cat_obj,
            topic=topic,
            slowmode_delay=min(max(0, slowmode), 21600),
            reason=mod_reason,
        )
        return {
            "result_str": f"Created text channel **#{new_ch.name}** (<#{new_ch.id}>) in category '{cat_obj.name if cat_obj else 'None'}'.",
            "entity_type": "channel",
            "entity_id": new_ch.id,
            "entity_name": new_ch.name,
            "description": f"Create text channel #{new_ch.name}",
            "rollback_func": lambda: new_ch.delete(reason="Action plan rollback by admin"),
        }

    cat_name_display = cat_obj.name if cat_obj else (str(category) if cat_staged else "None")
    ctx.staged_actions.append({
        "name": "create_text_channel",
        "action_type": "💬 Create Text Channel",
        "target_name": f"#{clean_name}",
        "target_id": "New Channel",
        "reason": reason or "Text channel creation requested",
        "description": f"Create text channel #{clean_name}",
        "impact_details": f"Category: {cat_name_display}, Slowmode: {slowmode}s, Topic: {topic or 'None'}.",
        "hierarchy_check": "Passed",
        "func": _execute_create_text_channel,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_text_channel",
        "channel_name": clean_name,
        "category": cat_name_display,
        "instruction": f"Creation of text channel #{clean_name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }



@registry.register(
    name="create_voice_channel",
    description="Create a new voice channel in the server with optional category and user limit. Requires 'manage_channels' permission. Stages the voice channel creation into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the voice channel (e.g. 'Lounge', 'Gaming 1')."},
            "category": {"type": "string", "description": "Category name or ID where voice channel should be placed (optional)."},
            "user_limit": {"type": "integer", "description": "Maximum user limit for voice channel (0 for unlimited, max 99)."},
            "reason": {"type": "string", "description": "Audit log reason for creating the voice channel."},
        },
        "required": ["name"],
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def create_voice_channel(
    ctx: ToolContext,
    name: str,
    category: Optional[Union[int, str]] = None,
    user_limit: int = 0,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Channel management can only be performed in a server."}

    cat_obj = None
    cat_staged = False
    if category:
        cat_channel = resolve_guild_channel(ctx.guild, category)
        if isinstance(cat_channel, discord.CategoryChannel):
            cat_obj = cat_channel
        else:
            for action in ctx.staged_actions:
                if action.get("name") == "create_category" and action.get("target_name", "").lower() == str(category).lower():
                    cat_staged = True
                    break

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Voice channel created'}"
    clean_name = name.strip()

    async def _execute_create_voice_channel():
        nonlocal cat_obj
        if not cat_obj and category:
            resolved = resolve_guild_channel(ctx.guild, category)
            if isinstance(resolved, discord.CategoryChannel):
                cat_obj = resolved

        new_vc = await ctx.guild.create_voice_channel(
            name=clean_name,
            category=cat_obj,
            user_limit=min(max(0, user_limit), 99),
            reason=mod_reason,
        )
        return {
            "result_str": f"Created voice channel 🔊 **{new_vc.name}** (`{new_vc.id}`) in category '{cat_obj.name if cat_obj else 'None'}'.",
            "entity_type": "channel",
            "entity_id": new_vc.id,
            "entity_name": new_vc.name,
            "description": f"Create voice channel 🔊 {new_vc.name}",
            "rollback_func": lambda: new_vc.delete(reason="Action plan rollback by admin"),
        }

    cat_name_display = cat_obj.name if cat_obj else (str(category) if cat_staged else "None")
    ctx.staged_actions.append({
        "name": "create_voice_channel",
        "action_type": "🔊 Create Voice Channel",
        "target_name": clean_name,
        "target_id": "New Voice Channel",
        "reason": reason or "Voice channel creation requested",
        "description": f"Create voice channel '{clean_name}'",
        "impact_details": f"Category: {cat_name_display}, User limit: {user_limit or 'Unlimited'}.",
        "hierarchy_check": "Passed",
        "func": _execute_create_voice_channel,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_voice_channel",
        "channel_name": clean_name,
        "category": cat_name_display,
        "instruction": f"Creation of voice channel '{clean_name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }



@registry.register(
    name="create_category",
    description="Create a new channel category in the server. Requires 'manage_channels' permission. Stages the category creation into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the new category (e.g. 'Information', 'Staff Area', 'Voice Channels')."},
            "reason": {"type": "string", "description": "Audit log reason for creating category."},
        },
        "required": ["name"],
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def create_category(ctx: ToolContext, name: str, reason: Optional[str] = None) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Category management can only be performed in a server."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Category created'}"
    clean_name = name.strip()

    async def _execute_create_category():
        new_cat = await ctx.guild.create_category(name=clean_name, reason=mod_reason)
        return {
            "result_str": f"Created category 📁 **{new_cat.name}** (`{new_cat.id}`).",
            "entity_type": "channel",
            "entity_id": new_cat.id,
            "entity_name": new_cat.name,
            "description": f"Create category 📁 {new_cat.name}",
            "rollback_func": lambda: new_cat.delete(reason="Action plan rollback by admin"),
        }

    ctx.staged_actions.append({
        "name": "create_category",
        "action_type": "📁 Create Category",
        "target_name": clean_name,
        "target_id": "New Category",
        "reason": reason or "Category creation requested",
        "description": f"Create category '{clean_name}'",
        "impact_details": "New channel category section for server structure.",
        "hierarchy_check": "Passed",
        "func": _execute_create_category,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_category",
        "category_name": clean_name,
        "instruction": f"Creation of category '{clean_name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="delete_channel",
    description="Delete a text channel, voice channel, or category by name or ID. Requires 'manage_channels' permission. Stages the deletion with Dry-Run impact analysis for confirmation.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The name, mention, or ID of the channel/category to delete."},
            "reason": {"type": "string", "description": "Reason for deleting the channel."},
        },
        "required": ["channel_id"],
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def delete_channel(ctx: ToolContext, channel_id: Union[int, str], reason: Optional[str] = None) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Channel management can only be performed in a server."}

    channel = resolve_guild_channel(ctx.guild, channel_id)
    if not channel:
        return {"error": f"Channel '{channel_id}' was not found in this server."}

    mod_reason = reason or f"Channel deletion requested via Dexel AI by {ctx.author.display_name}"
    is_category = isinstance(channel, discord.CategoryChannel)
    ch_type = "Category" if is_category else str(channel.type).capitalize()
    child_channels_count = len(channel.channels) if is_category else 0

    async def _execute_delete_channel():
        ch_name = channel.name
        ch_id_val = channel.id
        await channel.delete(reason=f"Dexel AI by {ctx.author.display_name}: {mod_reason}")
        return f"Deleted {ch_type} **#{ch_name}** (`{ch_id_val}`)."

    impact_desc = (
        f"Category will be permanently deleted (contains {child_channels_count} channels)."
        if is_category
        else f"Channel and its entire message history will be permanently deleted."
    )
    if ctx.channel and channel.id == ctx.channel.id:
        impact_desc += " ⚠️ (Active chat channel)"

    ctx.staged_actions.append({
        "name": "delete_channel",
        "action_type": f"🗑️ Delete {ch_type}",
        "target_name": channel.name,
        "target_id": channel.id,
        "reason": mod_reason,
        "description": f"Delete {ch_type} '#{channel.name}' ({channel.id})",
        "impact_details": impact_desc,
        "hierarchy_check": "Passed (Dexel bot has manage_channels permission)",
        "func": _execute_delete_channel,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "delete_channel",
        "channel_name": channel.name,
        "channel_id": channel.id,
        "channel_type": ch_type,
        "impact": impact_desc,
        "reason": mod_reason,
        "instruction": f"Deletion for {ch_type} '#{channel.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="edit_channel",
    description="Modify settings of an existing channel (name, topic, slowmode). Requires 'manage_channels' permission. Stages the edit into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The channel ID, mention, or name to edit. If omitted, edits current channel."},
            "name": {"type": "string", "description": "New channel name (optional)."},
            "topic": {"type": "string", "description": "New channel topic (optional)."},
            "slowmode": {"type": "integer", "description": "New slowmode delay in seconds (0 to 21600, optional)."},
            "reason": {"type": "string", "description": "Audit log reason for editing channel."},
        },
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def edit_channel(
    ctx: ToolContext,
    channel_id: Optional[Union[int, str]] = None,
    name: Optional[str] = None,
    topic: Optional[str] = None,
    slowmode: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Channel management can only be performed in a server."}

    target = resolve_guild_channel(ctx.guild, channel_id) if channel_id else ctx.channel
    if not target or not isinstance(target, (discord.TextChannel, discord.VoiceChannel, discord.CategoryChannel)):
        return {"error": f"Channel '{channel_id}' not found."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Channel modified'}"
    edit_kwargs = {"reason": mod_reason}

    if name is not None:
        edit_kwargs["name"] = name.strip()
    if topic is not None and hasattr(target, "topic"):
        edit_kwargs["topic"] = topic.strip()
    if slowmode is not None and hasattr(target, "slowmode_delay"):
        edit_kwargs["slowmode_delay"] = min(max(0, slowmode), 21600)

    async def _execute_edit_channel():
        await target.edit(**edit_kwargs)
        return f"Updated settings for #{target.name} (<#{target.id}>)."

    ctx.staged_actions.append({
        "name": "edit_channel",
        "action_type": "✏️ Edit Channel Settings",
        "target_name": f"#{target.name}",
        "target_id": target.id,
        "reason": reason or "Channel settings update requested",
        "description": f"Edit settings for #{target.name}",
        "impact_details": f"Name: {name or 'Unchanged'}, Topic: {topic or 'Unchanged'}, Slowmode: {slowmode if slowmode is not None else 'Unchanged'}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_channel,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_channel",
        "channel_name": target.name,
        "instruction": f"Settings update for #{target.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


# ==========================================
# 3. ANNOUNCEMENTS & EMBED TOOLS
# ==========================================

@registry.register(
    name="send_channel_message",
    description="Send a standard text message into a specified channel. Requires 'manage_messages' permission. Stages the message into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The target channel ID, mention, or name."},
            "content": {"type": "string", "description": "The text message content to send."},
        },
        "required": ["channel_id", "content"],
    },
    required_perm="manage_messages",
    category="admin",
    subagent="server_admin",
)
async def send_channel_message(
    ctx: ToolContext,
    channel_id: Union[int, str],
    content: str,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Sending messages to channels can only be performed in a server."}

    channel = resolve_guild_channel(ctx.guild, channel_id)
    if not channel or not isinstance(channel, (discord.TextChannel, discord.Thread)):
        return {"error": f"Text channel '{channel_id}' was not found."}

    clean_content = content.strip()

    async def _execute_send_msg():
        sent_msg = await channel.send(clean_content)
        return f"Sent message to #{channel.name} (<#{channel.id}>)."

    ctx.staged_actions.append({
        "name": "send_channel_message",
        "action_type": "💬 Send Channel Message",
        "target_name": f"#{channel.name}",
        "target_id": channel.id,
        "reason": f"Content: {clean_content[:100]}...",
        "description": f"Send message to #{channel.name}",
        "impact_details": f"Will post message to #{channel.name}.",
        "hierarchy_check": "Passed",
        "func": _execute_send_msg,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "send_channel_message",
        "channel_name": channel.name,
        "instruction": f"Posting message to #{channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="send_announcement_embed",
    description="Create and post a richly formatted announcement embed to a specified text channel. Requires 'manage_messages' permission. Stages the announcement into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The target text channel ID, mention, or name."},
            "title": {"type": "string", "description": "The announcement embed title."},
            "description": {"type": "string", "description": "The main announcement content/description in markdown."},
            "color": {"type": "string", "description": "Embed color hex (e.g. '#5865F2') or name (e.g. 'gold', 'blurple', 'purple')."},
            "fields": {
                "type": "array",
                "description": "Optional list of fields with 'name', 'value', and optional 'inline' boolean.",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "value": {"type": "string"},
                        "inline": {"type": "boolean"},
                    },
                    "required": ["name", "value"],
                },
            },
            "footer": {"type": "string", "description": "Optional footer text."},
        },
        "required": ["channel_id", "title", "description"],
    },
    required_perm="manage_messages",
    category="admin",
    subagent="server_admin",
)
async def send_announcement_embed(
    ctx: ToolContext,
    channel_id: Union[int, str],
    title: str,
    description: str,
    color: Optional[str] = None,
    fields: Optional[List[Dict[str, Any]]] = None,
    footer: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Announcement embeds can only be sent in a server."}

    channel = resolve_guild_channel(ctx.guild, channel_id)
    if not channel or not isinstance(channel, (discord.TextChannel, discord.Thread)):
        return {"error": f"Text channel '{channel_id}' was not found."}

    parsed_col = parse_color(color)
    embed = discord.Embed(
        title=title.strip(),
        description=description.strip(),
        color=parsed_col,
    )

    if fields:
        for f in fields[:10]:
            name_val = f.get("name", "Field")
            val_val = f.get("value", "")
            inline_val = bool(f.get("inline", False))
            if name_val and val_val:
                embed.add_field(name=name_val, value=val_val, inline=inline_val)

    footer_text = footer.strip() if footer else f"Posted by {ctx.author.display_name}"
    embed.set_footer(text=footer_text, icon_url=ctx.author.display_avatar.url)

    if ctx.guild.icon:
        embed.set_thumbnail(url=ctx.guild.icon.url)

    async def _execute_send_announcement():
        sent_msg = await channel.send(embed=embed)
        return f"Posted announcement embed **'{title}'** to #{channel.name} (<#{channel.id}>)."

    ctx.staged_actions.append({
        "name": "send_announcement_embed",
        "action_type": "📢 Post Announcement Embed",
        "target_name": f"#{channel.name}",
        "target_id": channel.id,
        "reason": f"Title: {title}",
        "description": f"Post announcement '{title}' to #{channel.name}",
        "impact_details": f"Will publish a public formatted announcement embed to #{channel.name}.",
        "hierarchy_check": "Passed",
        "func": _execute_send_announcement,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "send_announcement_embed",
        "channel_name": channel.name,
        "title": title,
        "instruction": f"Publishing announcement '{title}' to #{channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


# ==========================================
# 4. ADVANCED CHANNEL, EMOJI & AUDIT TOOLS
# ==========================================

@registry.register(
    name="clone_channel",
    description="Clone an existing text or voice channel copying all category placement, role permission overwrites, topic, and slowmode. Requires 'manage_channels' permission. Stages the clone into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The channel ID, mention, or name to clone. If omitted, clones the current channel."},
            "name": {"type": "string", "description": "Name for the cloned channel (optional, defaults to original name)."},
            "reason": {"type": "string", "description": "Audit log reason for cloning channel."},
        },
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def clone_channel(
    ctx: ToolContext,
    channel_id: Optional[Union[int, str]] = None,
    name: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Channel management can only be performed in a server."}

    target = resolve_guild_channel(ctx.guild, channel_id) if channel_id else ctx.channel
    if not target or not isinstance(target, (discord.TextChannel, discord.VoiceChannel)):
        return {"error": f"Channel '{channel_id}' was not found or cannot be cloned."}

    target_name = name.strip() if name else target.name
    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Channel cloned'}"

    async def _execute_clone_channel():
        new_ch = await target.clone(name=target_name, reason=mod_reason)
        return f"Cloned channel #{target.name} to **#{new_ch.name}** (<#{new_ch.id}>) with all permissions preserved."

    ctx.staged_actions.append({
        "name": "clone_channel",
        "action_type": "📑 Clone Channel",
        "target_name": f"#{target.name}",
        "target_id": target.id,
        "reason": reason or "Channel clone requested",
        "description": f"Clone #{target.name} -> #{target_name}",
        "impact_details": f"Duplicates #{target.name} with all category settings and role permission overwrites.",
        "hierarchy_check": "Passed",
        "func": _execute_clone_channel,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "clone_channel",
        "original_channel": target.name,
        "new_channel_name": target_name,
        "instruction": f"Cloning of #{target.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="get_server_audit_logs",
    description="Inspect recent server audit logs (bans, kicks, role edits, channel creation/deletion). Requires 'view_audit_log' permission.",
    parameters={
        "type": "object",
        "properties": {
            "action_type": {
                "type": "string",
                "description": "Filter by action type: 'ban', 'unban', 'kick', 'channel_create', 'channel_delete', 'role_create', 'role_delete', 'member_update', or 'all' (default 'all').",
            },
            "limit": {"type": "integer", "description": "Number of recent audit entries to fetch (1 to 15, default 5)."},
        },
    },
    required_perm="view_audit_log",
    category="admin",
    subagent="server_admin",
)
async def get_server_audit_logs(
    ctx: ToolContext,
    action_type: Optional[str] = "all",
    limit: int = 5,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Audit logs are only available in a server."}

    action_map = {
        "ban": discord.AuditLogAction.ban,
        "unban": discord.AuditLogAction.unban,
        "kick": discord.AuditLogAction.kick,
        "channel_create": discord.AuditLogAction.channel_create,
        "channel_delete": discord.AuditLogAction.channel_delete,
        "channel_update": discord.AuditLogAction.channel_update,
        "role_create": discord.AuditLogAction.role_create,
        "role_delete": discord.AuditLogAction.role_delete,
        "role_update": discord.AuditLogAction.role_update,
        "member_update": discord.AuditLogAction.member_update,
    }

    selected_action = action_map.get((action_type or "").lower())
    clamped_limit = min(max(1, limit), 15)

    entries_data = []
    try:
        async for entry in ctx.guild.audit_logs(limit=clamped_limit, action=selected_action):
            user_name = entry.user.display_name if entry.user else "Unknown"
            target_str = str(entry.target) if entry.target else "N/A"
            entries_data.append({
                "action": entry.action.name,
                "moderator": user_name,
                "target": target_str,
                "reason": entry.reason or "None provided",
                "timestamp": entry.created_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
            })
    except discord.Forbidden:
        return {"error": "Bot lacks 'view_audit_log' permission to inspect server audit logs."}
    except Exception as e:
        return {"error": f"Failed to retrieve audit logs: {str(e)}"}

    return {
        "server_name": ctx.guild.name,
        "filter": action_type or "all",
        "count": len(entries_data),
        "audit_logs": entries_data,
    }


@registry.register(
    name="list_server_emojis",
    description="List all custom emojis uploaded to the server with their IDs, names, animated status, and formatted tags.",
    parameters={"type": "object", "properties": {}},
    category="admin",
    subagent="server_admin",
)
async def list_server_emojis(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Custom emojis are only available in a server."}

    emojis = [
        {
            "id": e.id,
            "name": e.name,
            "animated": e.animated,
            "url": str(e.url),
            "format": f"<{'a' if e.animated else ''}:{e.name}:{e.id}>",
        }
        for e in ctx.guild.emojis
    ]

    return {
        "server_name": ctx.guild.name,
        "total_emojis": len(emojis),
        "emoji_limit": ctx.guild.emoji_limit,
        "emojis": emojis[:50],
    }


@registry.register(
    name="create_custom_emoji",
    description="Upload and create a new custom server emoji from an image URL. Requires 'manage_emojis' permission. Stages the emoji creation into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The alphanumeric name for the new emoji (2 to 32 characters, letters/numbers/underscores)."},
            "image_url": {"type": "string", "description": "Direct HTTP/HTTPS URL of the image to use (PNG, JPG, GIF). Max 256KB."},
            "reason": {"type": "string", "description": "Audit log reason for creating the emoji."},
        },
        "required": ["name", "image_url"],
    },
    required_perm="manage_emojis",
    category="admin",
    subagent="server_admin",
)
async def create_custom_emoji(
    ctx: ToolContext,
    name: str,
    image_url: str,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    import aiohttp

    if not ctx.guild:
        return {"error": "Custom emoji creation can only be performed in a server."}

    clean_name = re.sub(r"[^a-zA-Z0-9_]", "", name.strip())
    if len(clean_name) < 2 or len(clean_name) > 32:
        return {"error": f"Invalid emoji name '{name}'. Emoji names must be 2 to 32 alphanumeric characters."}

    if len(ctx.guild.emojis) >= ctx.guild.emoji_limit:
        return {"error": f"Server has reached its maximum emoji limit ({ctx.guild.emoji_limit})."}

    # Fetch and validate image
    from utils.network import UnsafeURLError, safe_get

    try:
        status, img_bytes, _, _ = await safe_get(image_url.strip(), timeout=8.0, max_bytes=256 * 1024 + 1)
    except UnsafeURLError as e:
        return {"error": f"That image address can't be fetched: {e}"}
    except Exception:
        return {"error": "Could not fetch the emoji image from that URL."}
    if status != 200:
        return {"error": f"Failed to download image from URL (HTTP {status})."}

    if len(img_bytes) > 256 * 1024:
        return {"error": f"Image file is too large ({len(img_bytes) // 1024}KB). Maximum allowed emoji size is 256KB."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Emoji created'}"

    async def _execute_create_emoji():
        new_emoji = await ctx.guild.create_custom_emoji(
            name=clean_name,
            image=img_bytes,
            reason=mod_reason,
        )
        return f"Created custom emoji **:{new_emoji.name}:** (<{'a' if new_emoji.animated else ''}:{new_emoji.name}:{new_emoji.id}>)."

    ctx.staged_actions.append({
        "name": "create_custom_emoji",
        "action_type": "😀 Create Custom Emoji",
        "target_name": f":{clean_name}:",
        "target_id": "New Emoji",
        "reason": reason or "Custom emoji upload",
        "description": f"Create emoji ':{clean_name}:'",
        "impact_details": f"Uploads custom server emoji from URL ({len(img_bytes) // 1024}KB).",
        "hierarchy_check": "Passed",
        "func": _execute_create_emoji,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_custom_emoji",
        "emoji_name": clean_name,
        "instruction": f"Creation of emoji ':{clean_name}:' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


# ==========================================
# 4. ADVANCED ROLE & CHANNEL HIERARCHY TOOLS
# ==========================================

@registry.register(
    name="edit_role_positions",
    description="Reorder server role hierarchy positions. Requires 'manage_roles' permission. Caller and bot cannot move roles higher than or equal to their highest role. Stages reordering into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "positions": {
                "type": "object",
                "description": "A dictionary mapping role names or IDs to their target integer position (e.g. {'Moderator': 10, 'Member': 5}).",
            },
            "reason": {"type": "string", "description": "Audit log reason for reordering roles."},
        },
        "required": ["positions"],
    },
    required_perm="manage_roles",
    category="admin",
    subagent="server_admin",
)
async def edit_role_positions(
    ctx: ToolContext,
    positions: Dict[str, int],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Role hierarchy reordering is server-only."}

    if not ctx.guild.me.guild_permissions.manage_roles:
        return {"error": "Dexel lacks the 'Manage Roles' permission in this server."}

    bot_top = ctx.guild.me.top_role
    author_top = ctx.author.top_role if hasattr(ctx.author, "top_role") else None
    role_positions_map = {}

    for r_key, pos_val in positions.items():
        role = resolve_guild_role(ctx.guild, r_key)
        if not role:
            return {"error": f"Role '{r_key}' was not found in this server."}

        if role.is_default():
            return {"error": "Cannot change the position of the @everyone role."}

        # Hierarchy checks
        if role >= bot_top:
            return {"error": f"Dexel cannot move role '{role.name}' which is higher than or equal to the bot's highest role ({bot_top.name})."}

        if ctx.author != ctx.guild.owner and author_top and role >= author_top:
            return {"error": f"You cannot move role '{role.name}' which is higher than or equal to your highest role ({author_top.name})."}

        new_pos = int(pos_val)
        if ctx.author != ctx.guild.owner and author_top and new_pos >= author_top.position:
            return {"error": f"You can't move '{role.name}' to position {new_pos}: it must stay below your highest role ({author_top.name})."}
        if new_pos >= bot_top.position:
            return {"error": f"Dexel can't move '{role.name}' to position {new_pos}: it must stay below Dexel's highest role."}
        role_positions_map[role] = new_pos

    if not role_positions_map:
        return {"error": "No valid roles provided to reorder."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Role positions updated'}"

    async def _execute_reorder_roles():
        await ctx.guild.edit_role_positions(role_positions_map, reason=mod_reason)
        return f"Reordered {len(role_positions_map)} roles in the server hierarchy."

    summary = ", ".join(f"@{r.name} -> pos {p}" for r, p in role_positions_map.items())
    ctx.staged_actions.append({
        "name": "edit_role_positions",
        "action_type": "🏷️ Reorder Role Hierarchy",
        "target_name": f"{len(role_positions_map)} Roles",
        "target_id": "Role Positions",
        "reason": reason or "Role positions updated",
        "description": f"Reorder role hierarchy: {summary}",
        "impact_details": f"Positions: {summary}.",
        "hierarchy_check": "Passed",
        "func": _execute_reorder_roles,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_role_positions",
        "roles_count": len(role_positions_map),
        "instruction": "Role position reordering is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="create_stage_channel",
    description="Create a new stage channel for live discussions, talks, and presentations. Requires 'manage_channels' permission. Stages creation into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The name of the new stage channel."},
            "category": {"type": "string", "description": "Category name or ID to place the stage channel in."},
            "topic": {"type": "string", "description": "Topic or description for the stage channel."},
            "reason": {"type": "string", "description": "Audit log reason for creating the stage channel."},
        },
        "required": ["name"],
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def create_stage_channel(
    ctx: ToolContext,
    name: str,
    category: Optional[Union[int, str]] = None,
    topic: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Stage channel creation is server-only."}

    if not ctx.guild.me.guild_permissions.manage_channels:
        return {"error": "Dexel lacks the 'Manage Channels' permission."}

    clean_name = name.strip().lower().replace(" ", "-")
    cat_obj = None
    if category:
        cat_obj = resolve_guild_channel(ctx.guild, category)
        if cat_obj and not isinstance(cat_obj, discord.CategoryChannel):
            return {"error": f"'{category}' is not a category channel."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Stage channel creation requested'}"

    async def _execute_create_stage():
        stage = await ctx.guild.create_stage_channel(
            name=clean_name,
            category=cat_obj,
            topic=topic,
            reason=mod_reason,
        )
        return f"Created stage channel **#{stage.name}** (<#{stage.id}>)."

    ctx.staged_actions.append({
        "name": "create_stage_channel",
        "action_type": "🎭 Create Stage Channel",
        "target_name": f"#{clean_name}",
        "target_id": "New Stage Channel",
        "reason": reason or "Stage channel creation requested",
        "description": f"Create stage channel '{clean_name}'",
        "impact_details": f"Category: {cat_obj.name if cat_obj else 'None'}, Topic: {topic or 'None'}.",
        "hierarchy_check": "Passed",
        "func": _execute_create_stage,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_stage_channel",
        "channel_name": clean_name,
        "instruction": f"Stage channel '#{clean_name}' creation is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="create_forum_channel",
    description="Create a new forum channel for community posts and categorized discussions. Requires 'manage_channels' permission. Stages creation into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The name of the new forum channel."},
            "category": {"type": "string", "description": "Category name or ID to place the forum channel in."},
            "topic": {"type": "string", "description": "Guidelines or topic description for the forum channel."},
            "nsfw": {"type": "boolean", "description": "Whether the forum channel is age-restricted (NSFW)."},
            "reason": {"type": "string", "description": "Audit log reason for creating the forum channel."},
        },
        "required": ["name"],
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def create_forum_channel(
    ctx: ToolContext,
    name: str,
    category: Optional[Union[int, str]] = None,
    topic: Optional[str] = None,
    nsfw: bool = False,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Forum channel creation is server-only."}

    if not ctx.guild.me.guild_permissions.manage_channels:
        return {"error": "Dexel lacks the 'Manage Channels' permission."}

    clean_name = name.strip().lower().replace(" ", "-")
    cat_obj = None
    if category:
        cat_obj = resolve_guild_channel(ctx.guild, category)
        if cat_obj and not isinstance(cat_obj, discord.CategoryChannel):
            return {"error": f"'{category}' is not a category channel."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Forum channel creation requested'}"

    async def _execute_create_forum():
        forum = await ctx.guild.create_forum_channel(
            name=clean_name,
            category=cat_obj,
            topic=topic,
            nsfw=nsfw,
            reason=mod_reason,
        )
        return f"Created forum channel **#{forum.name}** (<#{forum.id}>)."

    ctx.staged_actions.append({
        "name": "create_forum_channel",
        "action_type": "💬 Create Forum Channel",
        "target_name": f"#{clean_name}",
        "target_id": "New Forum Channel",
        "reason": reason or "Forum channel creation requested",
        "description": f"Create forum channel '{clean_name}'",
        "impact_details": f"Category: {cat_obj.name if cat_obj else 'None'}, NSFW: {nsfw}, Topic: {topic or 'None'}.",
        "hierarchy_check": "Passed",
        "func": _execute_create_forum,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_forum_channel",
        "channel_name": clean_name,
        "instruction": f"Forum channel '#{clean_name}' creation is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="set_channel_permissions",
    description="Set channel permission overwrites (allow/deny) for a role or a member. Requires 'manage_roles' and 'manage_channels' permissions. Stages changes into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "string", "description": "The channel name, mention, or ID."},
            "target": {"type": "string", "description": "The role or member name, mention, or ID."},
            "target_type": {
                "type": "string",
                "enum": ["role", "member"],
                "description": "Whether the target is a 'role' or 'member'. Defaults to role.",
            },
            "allow": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of permission names to grant/allow (e.g. ['view_channel', 'send_messages', 'read_message_history']).",
            },
            "deny": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of permission names to revoke/deny (e.g. ['send_messages', 'add_reactions']).",
            },
            "reason": {"type": "string", "description": "Audit log reason for setting permission overwrites."},
        },
        "required": ["channel_id", "target"],
    },
    required_perm="manage_roles",
    category="admin",
    subagent="server_admin",
)
async def set_channel_permissions(
    ctx: ToolContext,
    channel_id: Union[int, str],
    target: Union[int, str],
    target_type: str = "role",
    allow: Optional[List[str]] = None,
    deny: Optional[List[str]] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Channel permissions are server-only."}

    channel = resolve_guild_channel(ctx.guild, channel_id)
    if not channel or not isinstance(channel, (discord.TextChannel, discord.VoiceChannel, discord.CategoryChannel, discord.StageChannel, discord.ForumChannel)):
        return {"error": f"Channel '{channel_id}' was not found in this server."}

    if not ctx.guild.me.guild_permissions.manage_roles or not ctx.guild.me.guild_permissions.manage_channels:
        return {"error": "Dexel requires both 'Manage Roles' and 'Manage Channels' permissions."}

    # Resolve target
    t_type = target_type.lower().strip()
    target_obj: Optional[Union[discord.Role, discord.Member]] = None
    if t_type == "member":
        target_obj = await resolve_guild_member(ctx.guild, target)
        if not target_obj:
            return {"error": f"Member '{target}' was not found."}
    else:
        target_obj = resolve_guild_role(ctx.guild, target)
        if not target_obj:
            return {"error": f"Role '{target}' was not found."}

    is_owner = getattr(ctx.author, "id", None) in (ctx.guild.owner_id, config.OWNER_ID or -1)
    if not is_owner:
        caller_here = channel.permissions_for(ctx.author) if isinstance(ctx.author, discord.Member) else None
        if not caller_here or not (caller_here.view_channel and (caller_here.manage_roles or caller_here.administrator)):
            return {"error": "You need to see that channel and manage its permissions to change them."}
        author_top = getattr(ctx.author, "top_role", None)
        target_top = target_obj if isinstance(target_obj, discord.Role) else getattr(target_obj, "top_role", None)
        if author_top is not None and target_top is not None and target_top >= author_top and target_obj != ctx.author:
            return {"error": f"You can't change permissions for **{target_obj.name}**: it is at or above your highest role."}

    overwrite_dict = {}
    if allow:
        for p in allow:
            p_norm = p.lower().strip().replace(" ", "_")
            if hasattr(discord.Permissions, p_norm):
                overwrite_dict[p_norm] = True
    if deny:
        for p in deny:
            p_norm = p.lower().strip().replace(" ", "_")
            if hasattr(discord.Permissions, p_norm):
                overwrite_dict[p_norm] = False

    if not overwrite_dict:
        return {"error": "No valid permission names specified in allow or deny lists."}

    granted = discord.Permissions.none()
    for name, value in overwrite_dict.items():
        if value:
            setattr(granted, name, True)
    denied_grant = caller_cannot_grant(ctx, granted, channel)
    if denied_grant:
        return {"error": denied_grant}

    new_overwrite = discord.PermissionOverwrite(**overwrite_dict)
    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Permission overwrite updated'}"

    async def _execute_set_perms():
        await channel.set_permissions(target_obj, overwrite=new_overwrite, reason=mod_reason)
        return f"Updated permissions on <#{channel.id}> for **{target_obj.name}** [Allow: {', '.join(allow or []) or 'None'}, Deny: {', '.join(deny or []) or 'None'}]."

    ctx.staged_actions.append({
        "name": "set_channel_permissions",
        "action_type": "🔒 Set Channel Permissions",
        "target_name": f"#{channel.name} -> @{target_obj.name}",
        "target_id": str(channel.id),
        "reason": reason or "Permission overwrite updated",
        "description": f"Set permissions on #{channel.name} for {target_obj.name}",
        "impact_details": f"Allow: {', '.join(allow or []) or 'None'}, Deny: {', '.join(deny or []) or 'None'}.",
        "hierarchy_check": "Passed",
        "func": _execute_set_perms,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "set_channel_permissions",
        "channel": channel.name,
        "target": target_obj.name,
        "instruction": f"Permission overwrites on '#{channel.name}' are staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="edit_channel_positions",
    description="Reorder channel positions in the server or within a category. Requires 'manage_channels' permission. Stages reordering into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "positions": {
                "type": "object",
                "description": "A dictionary mapping channel names or IDs to their target integer position (e.g. {'general': 0, 'announcements': 1}).",
            },
            "category_id": {"type": "string", "description": "Optional category ID/name to scope the reordering."},
            "reason": {"type": "string", "description": "Audit log reason for reordering channels."},
        },
        "required": ["positions"],
    },
    required_perm="manage_channels",
    category="admin",
    subagent="server_admin",
)
async def edit_channel_positions(
    ctx: ToolContext,
    positions: Dict[str, int],
    category_id: Optional[Union[int, str]] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Channel reordering is server-only."}

    if not ctx.guild.me.guild_permissions.manage_channels:
        return {"error": "Dexel lacks the 'Manage Channels' permission."}

    cat_obj = None
    if category_id:
        cat_obj = resolve_guild_channel(ctx.guild, category_id)

    channel_positions_map = {}
    for ch_key, pos_val in positions.items():
        ch = resolve_guild_channel(ctx.guild, ch_key)
        if not ch:
            return {"error": f"Channel '{ch_key}' was not found in this server."}
        channel_positions_map[ch] = int(pos_val)

    if not channel_positions_map:
        return {"error": "No valid channels provided to reorder."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Channel positions updated'}"

    async def _execute_reorder_channels():
        await ctx.guild.edit_channel_positions(channel_positions_map, category=cat_obj, reason=mod_reason)
        return f"Reordered {len(channel_positions_map)} channels in the server."

    summary = ", ".join(f"#{c.name} -> pos {p}" for c, p in channel_positions_map.items())
    ctx.staged_actions.append({
        "name": "edit_channel_positions",
        "action_type": "📁 Reorder Channels",
        "target_name": f"{len(channel_positions_map)} Channels",
        "target_id": "Channel Positions",
        "reason": reason or "Channel positions updated",
        "description": f"Reorder channels: {summary}",
        "impact_details": f"Positions: {summary}.",
        "hierarchy_check": "Passed",
        "func": _execute_reorder_channels,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_channel_positions",
        "channels_count": len(channel_positions_map),
        "instruction": "Channel position reordering is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


# ==========================================
# 5. COMMUNITY ONBOARDING & WELCOME SCREEN
# ==========================================

@registry.register(
    name="get_guild_onboarding",
    description="Retrieve Community server onboarding settings (default channels, onboarding prompts, enabled state). Requires 'manage_guild' permission.",
    parameters={"type": "object", "properties": {}},
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def get_guild_onboarding(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Onboarding is server-only."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks the 'Manage Server' permission."}

    try:
        onboarding = await ctx.guild.onboarding()
        default_channels = [c.name for c in getattr(onboarding, "default_channels", [])]
        prompts = [getattr(p, "title", str(p)) for p in getattr(onboarding, "prompts", [])]

        return {
            "server": ctx.guild.name,
            "enabled": getattr(onboarding, "enabled", False),
            "default_channels_count": len(default_channels),
            "default_channels": default_channels,
            "prompts_count": len(prompts),
            "prompts": prompts,
        }
    except Exception as e:
        return {"error": f"Onboarding not configured or error fetching onboarding: {str(e)}"}


@registry.register(
    name="edit_guild_onboarding",
    description="Configure Community server onboarding settings. Note: Discord requires Community enabled, ≥7 default channels, and ≥5 open to @everyone. Requires 'manage_guild' permission. Stages changes into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "enabled": {"type": "boolean", "description": "Whether onboarding is enabled."},
            "default_channel_ids": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "List of default channel IDs (must have ≥7 channels).",
            },
            "reason": {"type": "string", "description": "Audit log reason for editing onboarding."},
        },
    },
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def edit_guild_onboarding(
    ctx: ToolContext,
    enabled: Optional[bool] = None,
    default_channel_ids: Optional[List[int]] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Onboarding is server-only."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks the 'Manage Server' permission."}

    if not hasattr(ctx.guild, "edit_onboarding"):
        return {"error": "Onboarding editing is not supported on this discord.py runtime version."}

    channels = []
    if default_channel_ids:
        if len(default_channel_ids) < 7:
            return {"error": "Discord Community Onboarding requires at least 7 default channels."}
        for c_id in default_channel_ids:
            ch = ctx.guild.get_channel(c_id)
            if not ch:
                return {"error": f"Channel with ID {c_id} not found."}
            channels.append(ch)

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Onboarding edit requested'}"

    async def _execute_edit_onboarding():
        kwargs = {}
        if enabled is not None:
            kwargs["enabled"] = enabled
        if channels:
            kwargs["default_channels"] = channels
        await ctx.guild.edit_onboarding(reason=mod_reason, **kwargs)
        return f"Updated Onboarding settings for **{ctx.guild.name}** [Enabled: {enabled}]."

    ctx.staged_actions.append({
        "name": "edit_guild_onboarding",
        "action_type": "🚀 Edit Community Onboarding",
        "target_name": ctx.guild.name,
        "target_id": str(ctx.guild.id),
        "reason": reason or "Onboarding edit requested",
        "description": f"Update onboarding settings for {ctx.guild.name}",
        "impact_details": f"Enabled: {enabled}, Default Channels: {len(channels)} channels.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_onboarding,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_guild_onboarding",
        "enabled": enabled,
        "instruction": "Community onboarding update is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="get_welcome_screen",
    description="Fetch the Community server welcome screen details (description and welcome channels).",
    parameters={"type": "object", "properties": {}},
    category="admin",
    subagent="server_admin",
)
async def get_welcome_screen(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Welcome screen is server-only."}

    try:
        ws = await ctx.guild.welcome_screen()
        channels = []
        for ch in getattr(ws, "welcome_channels", []):
            channels.append({
                "channel_id": getattr(ch, "channel_id", None),
                "description": getattr(ch, "description", ""),
                "emoji": getattr(ch, "emoji", None),
            })

        return {
            "server": ctx.guild.name,
            "description": getattr(ws, "description", ""),
            "enabled": getattr(ws, "enabled", False),
            "welcome_channels": channels,
        }
    except Exception as e:
        return {"error": f"Welcome screen not configured or error fetching welcome screen: {str(e)}"}


@registry.register(
    name="edit_welcome_screen",
    description="Edit the server welcome screen description and enabled status for Community servers. Requires 'manage_guild' permission. Stages changes into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "description": {"type": "string", "description": "The server description displayed on the welcome screen."},
            "enabled": {"type": "boolean", "description": "Whether the welcome screen is enabled."},
            "reason": {"type": "string", "description": "Audit log reason for editing welcome screen."},
        },
    },
    required_perm="manage_guild",
    category="admin",
    subagent="server_admin",
)
async def edit_welcome_screen(
    ctx: ToolContext,
    description: Optional[str] = None,
    enabled: Optional[bool] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Welcome screen is server-only."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks the 'Manage Server' permission."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Welcome screen edit requested'}"

    async def _execute_edit_welcome():
        kwargs = {}
        if description is not None:
            kwargs["description"] = description
        if enabled is not None:
            kwargs["enabled"] = enabled
        await ctx.guild.edit_welcome_screen(reason=mod_reason, **kwargs)
        return f"Updated Welcome Screen for **{ctx.guild.name}** [Enabled: {enabled}]."

    ctx.staged_actions.append({
        "name": "edit_welcome_screen",
        "action_type": "👋 Edit Welcome Screen",
        "target_name": ctx.guild.name,
        "target_id": str(ctx.guild.id),
        "reason": reason or "Welcome screen edit requested",
        "description": f"Update welcome screen for {ctx.guild.name}",
        "impact_details": f"Enabled: {enabled}, Description: {description or 'Unchanged'}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_welcome,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_welcome_screen",
        "enabled": enabled,
        "instruction": "Welcome screen update is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }

